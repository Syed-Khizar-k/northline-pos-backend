"""
Terminal bridge — attaches a card machine the POS has no built-in driver for.

Run it on a computer in the restaurant that can reach the card machine (the same network, or
the USB/serial cable). It asks the POS once a second for payments to take, drives the machine,
and reports the result. The POS adds a payment to the cheque only when this reports "approved".

    python terminal_bridge.py --server https://pos.example.com --key <bridge key from Settings>
    python terminal_bridge.py --server http://127.0.0.1:8000 --key <key> --terminal "Front till"

Needs Python 3.9+ and nothing else. Out of the box it uses the ConsoleMachine below, which
asks the person at the keyboard whether the card was approved — enough to see the whole flow.
To attach a real machine, write a class with the same two methods using the machine maker's
SDK or protocol (Moneris, Global Payments, Clover, PAX, Ingenico, Verifone …) and pass it to
run() at the bottom of this file.
"""
import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


class Machine:
    """What the bridge needs from a card machine. Amounts are in cents."""

    def sale(self, amount, currency, order_number, cancelled):
        """
        Take one payment and return when the machine is done:
            {'status': 'approved', 'brand': 'visa' | 'mastercard' | 'amex' | 'interac', 'reference': '<auth code>'}
            {'status': 'declined', 'message': 'why'}
            {'status': 'cancelled'}
        `cancelled` is a threading.Event set when the till asks to stop — tell the machine to
        cancel, then return what the machine says (it may still have approved the card).
        Never return 'approved' unless the machine said so: the POS records money on it.
        """
        raise NotImplementedError


class ConsoleMachine(Machine):
    """Stand-in for trying the bridge: the person at this keyboard plays the card machine."""

    def sale(self, amount, currency, order_number, cancelled):
        print(f'\n>>> Order #{order_number}: charge {amount / 100:.2f} {currency} on the card machine.')
        answer = input('    Approved? [y = approved, n = declined, c = cancelled] ').strip().lower()
        if answer == 'y':
            brand = input('    Card [visa / mastercard / amex / interac] ').strip().lower() or 'visa'
            return {'status': 'approved', 'brand': brand, 'reference': f'MANUAL-{int(time.time())}'}
        if answer == 'n':
            return {'status': 'declined', 'message': 'Declined on the machine'}
        return {'status': 'cancelled'}


def call(server, key, method, path, body=None):
    req = urllib.request.Request(
        f'{server.rstrip("/")}/api/terminal-bridge/{urllib.parse.quote(key, safe="")}/{path}', method=method,
        data=json.dumps(body).encode() if body is not None else None, headers={'Content-Type': 'application/json'},
    )
    with urllib.request.urlopen(req, timeout=15) as res:
        raw = res.read()
        return json.loads(raw) if raw else None


def report(server, key, charge_id, result):
    """A result must reach the POS: keep trying through a dropped connection rather than lose an approved payment."""
    while True:
        try:
            return call(server, key, 'POST', f'charges/{charge_id}', result)
        except urllib.error.HTTPError as e:
            print(f'    The POS refused the result ({e.code}): {e.read().decode(errors="replace")}')
            return None
        except OSError as e:
            print(f'    Cannot reach the POS ({e}); trying again in 3 seconds…')
            time.sleep(3)


def run(server, key, terminal, machine):
    print(f'Terminal bridge running for {server}' + (f' · terminal "{terminal}"' if terminal else '') + ' — Ctrl+C to stop.')
    query = 'next' + (f'?terminal={urllib.parse.quote(terminal)}' if terminal else '')
    cancels = {}  # charge id → Event, for the payment being taken

    def take(job):
        result = {'status': 'declined', 'message': 'The terminal bridge failed'}
        try:
            result = machine.sale(job['amount'], job['currency'], job['orderNumber'], cancels[job['id']])
        except Exception as e:  # a fault in the adapter must not be reported as an approval
            print(f'    The machine adapter failed: {e!r}')
        finally:
            print(f'    Order #{job["orderNumber"]}: {result.get("status")}')
            report(server, key, job['id'], result)
            cancels.pop(job['id'], None)

    while True:
        try:
            todo = call(server, key, 'GET', query) or {}
        except urllib.error.HTTPError as e:
            if e.code == 404:
                sys.exit('The POS does not know this bridge key. Copy it again from Settings → Card terminal.')
            todo = {}
        except OSError:
            todo = {}
        for charge_id in todo.get('cancel', []):
            if charge_id in cancels:
                cancels[charge_id].set()
        job = todo.get('charge')
        if job:
            cancels[job['id']] = threading.Event()
            # taken on its own thread so the loop keeps listening for "cancel" while the guest is at the machine
            threading.Thread(target=take, args=(job,), daemon=True).start()
        time.sleep(1)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description='Connect a card machine to the POS.')
    p.add_argument('--server', required=True, help='Address of the POS, e.g. https://pos.example.com')
    p.add_argument('--key', required=True, help='Bridge key from Settings → Card terminal')
    p.add_argument('--terminal', default='', help='Only take payments sent to this terminal name (one bridge per till)')
    args = p.parse_args()
    try:
        run(args.server, args.key, args.terminal, ConsoleMachine())  # ← swap in your machine's class here
    except KeyboardInterrupt:
        print('\nStopped.')
