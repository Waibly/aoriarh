"""Règle unique de mot de passe (inscription et changement de mot de passe).

Le frontend affiche les mêmes règles en direct (register/page.tsx, account/page.tsx).
"""

PASSWORD_MIN_LENGTH = 8


def validate_password_strength(v: str) -> str:
    if len(v) < PASSWORD_MIN_LENGTH:
        raise ValueError(
            f"Le mot de passe doit contenir au moins {PASSWORD_MIN_LENGTH} caractères"
        )
    if not any(char.isupper() for char in v):
        raise ValueError("Le mot de passe doit contenir au moins une majuscule")
    if not any(char.isdigit() for char in v):
        raise ValueError("Le mot de passe doit contenir au moins un chiffre")
    if not any(not char.isalnum() for char in v):
        raise ValueError("Le mot de passe doit contenir au moins un caractère spécial")
    return v
