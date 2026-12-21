"""
Outgoing email, the "forgot my password" flow, and purchase orders.

Email is set up with the EMAIL_* settings (see config/settings.py). With none set and DEBUG on,
messages are written to the `sent_emails` folder instead of being sent, so the flows can be tried.
"""
import logging

from django.conf import settings
from django.contrib.auth.hashers import check_password
from django.core import signing
from django.core.mail import EmailMessage
from django.db import transaction

from . import state
from .api import ApiError, as_uuid, client_ip, endpoint, number, text, throttle
from .models import AuthToken, InventoryItem, PurchaseOrder, User
from .tax import round2
from .views import audit, bump, clean_password, lock

log = logging.getLogger(__name__)

RESET_MINUTES = 60
_RESET_SALT = 'pos.password-reset'


def email_ready():
    """Whether a message handed to send_email goes anywhere (a mail server, or the folder used while developing)."""
    return settings.EMAIL_READY


def send_email(to, subject, body, reply_to=None):
    if not email_ready():
        return False
    try:
        EmailMessage(subject, body, settings.DEFAULT_FROM_EMAIL, [to], reply_to=[reply_to] if reply_to else None).send()
        return True
    except Exception:
        log.exception('email to %s failed', to)
        return False


# ---- forgot my password ------------------------------------------------------------------------

def _fingerprint(user):
    # ties the link to the password it replaces: once the password changes, the link is dead
    return user.password[-12:]


def reset_token(user):
    return signing.dumps({'u': user.pk, 'f': _fingerprint(user)}, salt=_RESET_SALT)


def _user_for(token):
    try:
        data = signing.loads(token if isinstance(token, str) else '', salt=_RESET_SALT, max_age=RESET_MINUTES * 60)
    except signing.BadSignature:  # includes an expired link
        return None
    user = User.objects.select_related('restaurant').filter(pk=data.get('u'), is_active=True).first()
    if user is None or _fingerprint(user) != data.get('f'):
        return None
    return user


@endpoint('POST', auth=False)
def forgot_password(request, user, body):
    """
    Email a link to choose a new password. The reply is the same whether or not the address has
    an account, so nobody can use this to find out who is signed up.
    """
    email = text(body, 'email', 254, required=True).lower()
    throttle(f'forgot:{client_ip(request)}', 8, 900)
    throttle(f'forgot:{email}', 3, 900)
    if not email_ready():
        raise ApiError(503, 'Password emails are not set up on this system. Ask your restaurant owner or manager to reset your password.', 'no_email')
    member = User.objects.filter(email=email, is_active=True).exclude(status='removed').first()
    if member is not None:
        link = f"{settings.PUBLIC_URL.rstrip('/')}/reset/{reset_token(member)}"
        send_email(
            member.email, 'Choose a new password',
            f'Hello {member.name or member.email},\n\nSomeone asked to reset the password for this account. To choose a new password, open this link within {RESET_MINUTES} minutes:\n\n{link}\n\n'
            'If this was not you, ignore this email — your password stays as it is.\n',
        )
    return {'ok': True}


@endpoint('GET', 'POST', auth=False)
def reset_with_link(request, user, body, token):
    """GET: is the link still good (and whose is it)? POST: set the new password and sign the account out everywhere."""
    throttle(f'resetlink:{client_ip(request)}', 30, 600)
    member = _user_for(token)
    if member is None:
        raise ApiError(410, 'This link has expired or was already used. Ask for a new one from the sign-in page.', 'expired')
    if request.method == 'GET':
        return {'email': member.email}
    password = clean_password(body, member)
    if check_password(password, member.password):
        raise ApiError(400, 'Choose a password different from the current one')
    member.set_password(password)
    member.must_change_password = False
    member.save(update_fields=['password', 'must_change_password'])
    AuthToken.objects.filter(user=member).delete()
    return {'ok': True, 'email': member.email}


# ---- purchase orders ---------------------------------------------------------------------------

def po_json(p):
    return {
        'id': str(p['id']), 'number': p['number'], 'supplier': p['supplier'], 'email': p['email'], 'emailed': p['emailed'], 'lines': p['lines'], 'total': p['total'],
        'status': p['status'], 'note': p['note'], 'createdBy': p['created_by'], 'createdAt': p['created_at'], 'receivedAt': p['received_at'],
    }


def po_text(r, p):
    rows = '\n'.join(f"  {line['qty']:g} {line['unit']}  {line['name']}  @ ${line['unitCost']:.2f}" for line in p.lines)
    s = r.settings
    return (
        f"Purchase order {p.number}\nFrom: {r.name}\n{s.get('address', '')}\n{s.get('phone', '')}\n\nPlease supply:\n\n{rows}\n\n"
        f"Estimated total before tax: ${p.total:.2f}\n" + (f"\nNote: {p.note}\n" if p.note else '') + f"\nOrdered by {p.created_by}.\n"
    )


def _reply(r, user):
    return {**state.inventory_payload(r, user), 'versions': bump(r, 'inventory')}


@endpoint('POST', screens=('inventory',))
def create_purchase_orders(request, user, body):
    """
    One order per supplier. Quantities come from the request; names, units and prices from the
    stock list. With an email address for the supplier (and email set up) the order is emailed;
    either way it is recorded as on order and can be printed.
    """
    raw = body.get('orders')
    if not isinstance(raw, list) or not 1 <= len(raw) <= 30 or not all(isinstance(o, dict) for o in raw):
        raise ApiError(400, 'Nothing to order')
    made = []
    with transaction.atomic():
        r = lock(user)
        stock = {str(i.id): i for i in InventoryItem.objects.filter(restaurant_id=r.id)}
        emails = dict(r.settings.get('supplierEmails') or {})
        count = PurchaseOrder.objects.filter(restaurant_id=r.id).count()
        for o in raw:
            supplier = text(o, 'supplier', 80) or 'No supplier'
            email = text(o, 'email', 254).lower()
            if email and ('@' not in email or ' ' in email):
                raise ApiError(400, f'The email address for {supplier} is not valid')
            lines_in = o.get('lines')
            if not isinstance(lines_in, list) or not 1 <= len(lines_in) <= 200 or not all(isinstance(x, dict) for x in lines_in):
                raise ApiError(400, f'Nothing to order from {supplier}')
            lines = []
            for x in lines_in:
                item = stock.get(str(x.get('itemId')))
                if item is None:
                    raise ApiError(409, 'A stock item on this order no longer exists')
                qty = number(x, 'qty', 0.01, 1000000)
                lines.append({'itemId': str(item.id), 'name': item.name, 'unit': item.unit, 'qty': qty, 'unitCost': item.unit_cost})
            count += 1
            p = PurchaseOrder.objects.create(
                restaurant_id=r.id, number=f'PO-{count:04d}', supplier=supplier, email=email, lines=lines, total=round2(sum(x['qty'] * x['unitCost'] for x in lines)),
                note=text(o, 'note', 300), created_by=user.name or user.email, created_at=state.now_ms(),
            )
            if email:
                emails[supplier] = email
            made.append(p)
        if emails != (r.settings.get('supplierEmails') or {}):
            r.settings = {**r.settings, 'supplierEmails': emails}
            r.save(update_fields=['settings'])
        audit(r, user, 'inventory.purchase_orders', numbers=[p.number for p in made])
        out = _reply(r, user)
    # sent after the orders are saved: a mail server that is slow or down never loses an order
    for p in made:
        if p.email and send_email(p.email, f'Purchase order {p.number} from {r.name}', po_text(r, p), reply_to=user.email):
            PurchaseOrder.objects.filter(pk=p.pk).update(emailed=True)
    if any(p.email for p in made):
        out = {**out, **state.inventory_payload(r, user)}
    return out


@endpoint('POST', screens=('inventory',))
def purchase_order_action(request, user, body, pid):
    """receive: the delivery arrived — what came is added to stock. cancel: the order is called off."""
    action = body.get('action')
    with transaction.atomic():
        r = lock(user)
        p = PurchaseOrder.objects.filter(pk=as_uuid(pid, 'purchase order'), restaurant_id=r.id).first()
        if p is None:
            raise ApiError(404, 'Purchase order not found')
        if p.status != 'ordered':
            raise ApiError(409, f'This order is already {p.status}')
        if action == 'cancel':
            p.status = 'cancelled'
        elif action == 'receive':
            got = body.get('received')
            if got is not None and not isinstance(got, dict):
                raise ApiError(400, 'received is not valid')
            today = state.today_of(r)
            for line in p.lines:
                qty = number(got, line['itemId'], 0, 1000000) if got and line['itemId'] in got else line['qty']
                line['received'] = qty
                item = InventoryItem.objects.filter(pk=line['itemId'], restaurant_id=r.id).first()
                if item is not None and qty:
                    item.on_hand = round(item.on_hand + qty, 3)
                    item.last_count = today
                    item.save(update_fields=['on_hand', 'last_count'])
            p.status, p.received_at = 'received', state.now_ms()
        else:
            raise ApiError(400, 'Unknown action')
        p.save()
        audit(r, user, f'inventory.po_{action}', number=p.number)
        return _reply(r, user)
