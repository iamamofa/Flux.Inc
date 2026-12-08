from django.contrib.auth.backends import ModelBackend
from django.contrib.auth import get_user_model

User = get_user_model()

class EmailBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        if username is None or password is None:
            return None

        # Staff may share an email address with their researcher account. Select
        # eligible accounts before checking passwords; never choose an arbitrary
        # account just because it happens to be first in the database.
        candidates = User.objects.filter(
            email__iexact=username.strip(), is_staff=False, is_superuser=False,
        )
        matched_user = None
        found_candidate = False
        for user in candidates:
            found_candidate = True
            if user.check_password(password) and self.user_can_authenticate(user):
                if matched_user is not None:
                    # Two accounts with the same credentials are ambiguous.
                    return None
                matched_user = user
        if not found_candidate:
            # Match Django's missing-user password hashing to reduce timing leaks.
            User().set_password(password)
        return matched_user
