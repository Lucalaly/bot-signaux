# Bot de signaux Telegram : or/USD et or/EUR

Toutes les 15 minutes, ce bot regarde les prix de l'**or/USD (XAU/USD)** et de l'**or/EUR (XAU/EUR)**. Quand un signal apparaît, il t'envoie un message **Telegram sur ton iPhone** :

> 🟢 ACHAT OR (XAU/USD) à 3686.30
> Stop 3658.19 (−28.11) | Objectif 3742.51 (+56.22)

Il te prévient aussi quand l'objectif ou le stop est touché. Il tourne gratuitement sur GitHub, même quand ton ordinateur est éteint.

**Il ne passe aucun ordre.** C'est un outil d'analyse : il ne prévoit pas le marché et ce n'est pas un conseil en investissement. Teste-le plusieurs semaines sur un compte démo.

## La règle

Elle est calculée sur des bougies d'1 heure, une fois qu'elles sont fermées :

- 🟢 **ACHAT** : l'EMA 20 croise au-dessus de l'EMA 50 et le prix est au-dessus de l'EMA 200.
- 🔴 **VENTE** : l'inverse.
- **Stop** : 1,5 fois l'ATR 14. **Objectif** : 2 fois la distance du stop.

**Prix de l'or.** Les sources gratuites ne donnent pas l'or au comptant. Le bot utilise donc le contrat à terme sur l'or (GC=F), et calcule l'or/EUR en divisant l'or/USD par l'EUR/USD. Ces prix sont un peu au-dessus de ceux de ton courtier. Les écarts entre parenthèses, par exemple (−28.11) et (+56.22), te donnent la distance du stop et de l'objectif : applique-les au prix affiché par ton courtier.

---

## Installation (environ 10 minutes)

### 1. Créer ton bot Telegram

1. Dans Telegram, ouvre **@BotFather** et envoie `/newbot`. Choisis un nom, puis un identifiant qui finit par `bot`.
2. BotFather te donne une **clé** (le token), qui ressemble à `123456789:AA...`. **Garde-la pour toi** et ne l'envoie à personne.
3. Ouvre ton nouveau bot et appuie sur **Démarrer** (`/start`). Sans ça, il ne peut pas t'écrire.
4. Ouvre **@userinfobot** et envoie-lui n'importe quel message. Il te répond avec ton **Id** (un nombre) : c'est ton `TELEGRAM_CHAT_ID`.

### 2. Mettre le bot sur GitHub

1. Crée un compte sur [github.com](https://github.com) si tu n'en as pas.
2. Clique sur **New repository**. Donne un nom (par exemple `bot-signaux`), choisis **Public**, puis clique sur **Create repository**.
   - Avec **Public**, les minutes GitHub sont illimitées. Ta clé Telegram reste secrète grâce à l'étape 3.
   - Si tu préfères **Private**, le quota gratuit ne suffit pas pour un passage toutes les 15 minutes. Remplace `*/15` par `*/30` dans le fichier de l'étape 2.4.
3. Clique sur **Add file → Upload files**, ajoute `signal_bot.py`, puis clique sur **Commit changes**.
4. Clique sur **Add file → Create new file**. Comme nom, tape exactement `.github/workflows/signals.yml`. Colle le contenu du fichier `signals.yml`, puis clique sur **Commit changes**.

### 3. Donner tes clés à GitHub (en secret)

Dans ton dépôt : **Settings → Secrets and variables → Actions → New repository secret**. Ajoute deux secrets :

| Name | Secret |
|---|---|
| `TELEGRAM_TOKEN` | la clé donnée par BotFather |
| `TELEGRAM_CHAT_ID` | ton Id donné par @userinfobot |

### 4. Tester

1. Va dans l'onglet **Actions**. Si GitHub le demande, active les workflows.
2. Clique sur **Signaux Telegram**, puis **Run workflow**. Coche **Envoyer un message de test**, puis clique sur **Run workflow**.
3. Dans la minute, tu reçois « ✅ Bot de signaux connecté » sur Telegram, avec l'état de l'or/USD et de l'or/EUR.

Ensuite, le bot tourne tout seul toutes les 15 minutes. Au premier passage automatique, tu reçois « 🚀 Bot de signaux démarré », puis uniquement les nouveaux signaux.

---

## Bon à savoir

- **Statistiques.** Chaque message de démarrage ou de test donne le taux de réussite sur les 60 derniers jours. Avec un objectif à 2 fois le risque, il faut plus de 33 % de réussite pour être rentable, **sans compter le spread**. Si un marché reste sous ce seuil, ne suis pas ses signaux.
- **Retards.** GitHub peut lancer le bot avec quelques minutes de retard. Les signaux restent ceux de la bougie fermée, avec son heure dans le message.
- **Week-end.** Le marché est fermé, donc aucun signal. Le bot reprend tout seul le dimanche soir.
- **Mise en pause automatique.** GitHub met en pause les tâches automatiques d'un dépôt resté 60 jours sans activité. Ici, le bot enregistre son état (`state.json`) chaque heure, ce qui compte comme de l'activité. Si un jour tu ne reçois plus rien, va dans **Actions** et réactive le workflow.

## En cas de problème

- **Aucun message reçu** : dans **Actions**, ouvre le dernier passage et lis l'erreur.
  - « Telegram a refusé le message » : vérifie les deux secrets, et que tu as bien appuyé sur **Démarrer** dans ton bot.
  - « Prix indisponibles » : Yahoo Finance a bloqué la demande. Le bot réessaie automatiquement au passage suivant.
  - Erreur à l'étape « Sauvegarder l'état » : va dans **Settings → Actions → General → Workflow permissions** et choisis **Read and write permissions**.

## Tester sur ton Mac (facultatif)

```bash
python3 signal_bot.py --history
```

Cette commande affiche les 10 derniers signaux de chaque marché et les statistiques, sans rien envoyer.
