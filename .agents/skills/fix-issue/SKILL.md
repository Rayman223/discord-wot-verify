---
name: fix-issue
description: "Traiter une issue GitHub de discord-wot-verify, de son analyse à la PR liée, avec une branche dédiée et les vérifications Python du dépôt. À utiliser pour « fix issue #X » ou « résous l’issue #X »."
---

# Corriger une issue GitHub

Invoquer avec `$fix-issue 46` ou « utilise fix-issue pour l’issue #46 ».
Travailler sur `Rayman223/discord-wot-verify`. Lire les instructions locales,
la section « Development and checks » du `README.md` et la documentation
du comportement concerné.

## 1. Lire l’issue et préparer la branche

1. Lire le titre, la description, les labels, les commentaires et les liens
   avec `gh issue view <num> --repo Rayman223/discord-wot-verify --comments`.
   Repérer les critères d’acceptation ainsi que les branches et PR existantes.
2. Pour le parcours complet, s’assigner l’issue si elle est libre et que les
   droits GitHub le permettent. Lire son login avec `gh api user --jq .login`,
   puis utiliser l’API REST pour éviter la mutation GraphQL de `gh issue edit`.

   ```bash
   gh api repos/Rayman223/discord-wot-verify/issues/<num>/assignees -X POST -f 'assignees[]=<login>'
   ```

3. Vérifier `git status --short` et préserver le travail local hors périmètre.
   Utiliser un worktree isolé si le changement de branche risque de le déplacer.
4. Mettre à jour la référence distante et créer la branche dédiée.

   ```bash
   git fetch origin main
   git switch -c fix/<num>-<slug> origin/main
   git merge-base --is-ancestor origin/main HEAD
   git log --oneline origin/main..HEAD
   ```

   Utiliser `feat/<num>-<slug>` pour une fonctionnalité. Sur une branche
   neuve, la vérification d’ancêtre doit réussir et le journal doit être
   vide. Vérifier le checkout avant d’éditer. Réutiliser une branche de
   l’issue après avoir vérifié ses commits et sa base. Si elle dépend d’une
   autre branche, utiliser la base correspondante pour la PR et l’indiquer.

## 2. Planifier et implémenter

- Prévoir les étapes selon la complexité et reprendre les critères
  d’acceptation dans les vérifications. Si un plan écrit est demandé,
  y inclure le contexte, les fichiers concernés et la recette de bout
  en bout. Terminer par le modèle Codex et l’effort recommandés parmi les
  options réellement disponibles, avec une justification courte.
- Adapter l’implémentation Python dans `wot_verify/` et les vérifications
  correspondantes dans `tests/`. Pour les textes visibles dans Discord ou
  sur le web, mettre à jour les clés correspondantes dans les deux catalogues
  `wot_verify/locales/en.json` et `wot_verify/locales/fr.json`, puis utiliser
  le mécanisme de traduction existant dans `wot_verify/i18n.py`.
- Pour un changement de schéma, ajouter un fichier SQL numéroté et idempotent
  dans `wot_verify/migrations/`. Vérifier le démarrage avec une base neuve
  et la mise à niveau d’une base temporaire au schéma précédent.
- Si l’issue change le comportement public ou la configuration, mettre à
  jour les passages concernés du `README.md`, de `.env.example` ou de
  `docs/` selon le changement.

## 3. Vérifier

Utiliser Python 3.12. Si nécessaire, préparer le venv du dépôt selon le
`README.md`.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/pip install -e '.[dev]'
```

Lancer les contrôles de `.github/workflows/qa.yml` avant le commit.

```bash
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/pytest -q
```

Utiliser les bases SQLite temporaires et les doublures Discord/Wargaming
des tests. Consigner les résultats et les contrôles bloqués avec leur raison.

## 4. Committer et ouvrir la PR

- Vérifier le diff et indexer explicitement les fichiers de l’issue.
  Utiliser `fix(#<num>): <description>`, `feat(#<num>): <description>`
  ou `chore(#<num>): <description>`.
- Pour le parcours complet, pousser la branche et réutiliser sa PR si elle
  existe. Sinon, créer une PR vers `main` ou vers la base identifiée plus
  haut. Respecter toute demande de s’arrêter à une étape intermédiaire.

```bash
git push -u origin <branche>
gh pr create --repo Rayman223/discord-wot-verify --base main --head <branche> --title '<type>(#<num>): <description>' --body-file <fichier-description>
```

Écrire la description dans un fichier temporaire avec `Closes #<num>`, le
résumé du changement et les résultats des contrôles. Rapporter l’URL de la PR
et les vérifications locales. La CI QA se déclenche à l’ouverture ou à la
mise à jour de la PR. L’utilisateur vérifie ses résultats et décide de la fusion.
