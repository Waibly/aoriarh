// Mêmes règles que le backend (backend/app/schemas/password.py) : affichées en
// direct sous le champ pour que l'utilisateur voie ce qui manque pendant la saisie.
export const PASSWORD_MIN_LENGTH = 8;

export const PASSWORD_RULES: { label: string; test: (v: string) => boolean }[] = [
  {
    label: `${PASSWORD_MIN_LENGTH} caractères`,
    test: (v) => v.length >= PASSWORD_MIN_LENGTH,
  },
  { label: "1 majuscule", test: (v) => /[A-Z]/.test(v) },
  { label: "1 chiffre", test: (v) => /\d/.test(v) },
  { label: "1 symbole", test: (v) => /[^A-Za-z0-9]/.test(v) },
];
