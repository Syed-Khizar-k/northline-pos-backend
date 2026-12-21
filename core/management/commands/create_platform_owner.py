import secrets

from django.core.management.base import BaseCommand, CommandError

from core.models import User


class Command(BaseCommand):
    help = 'Create (or reset the password of) the platform owner: the superuser who sees every restaurant and user.'

    def add_arguments(self, parser):
        parser.add_argument('--email', required=True)
        parser.add_argument('--password', help='Omit to have a strong one generated and printed once.')
        parser.add_argument('--name', default='Platform owner')

    def handle(self, *args, email, password, name, **options):
        email = email.strip().lower()
        generated = not password
        password = password or secrets.token_urlsafe(12)
        user = User.objects.filter(email=email).first()
        if user and not user.is_superuser:
            raise CommandError('That email belongs to a restaurant account. Use a different one.')
        if user:
            user.set_password(password)
            user.save()
            self.stdout.write(self.style.SUCCESS(f'Password reset for platform owner {email}'))
        else:
            User.objects.create_superuser(email, password, name=name)
            self.stdout.write(self.style.SUCCESS(f'Platform owner created: {email}'))
        if generated:
            self.stdout.write(f'Password: {password}')
