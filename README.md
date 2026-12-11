# Archived — Migrated to Thal Bots

This repository has been archived.

The Lemmy RSS publishing bot has been migrated into **Thal Bots**, a unified project that shares infrastructure across Mastodon and Lemmy.

All future development, maintenance, and updates will take place in the new repository.

**New home:** https://github.com/habitant5830/Thal-Bots

Thank you for your interest in this project.

**Thal · Independent automation**

# Thal Lemmy Bot

An automated RSS bot that collects Linux, open-source, and technology news from configured feeds and publishes updates to Lemmy communities.

## ✨ Features

- 📰 Collects articles from multiple RSS feeds.
- 🤖 Automatically publishes news to Lemmy communities.
- 🔄 Prevents duplicate article submissions.
- ⏱️ Applies publishing limits to avoid flooding communities.
- 🛡️ Includes safe dry-run and publication controls.
- 💾 Maintains publication history using SQLite.

## 🚀 Setup

**1. Clone the repository**

```bash
git clone https://github.com/habitant5830/Thal-Lemmy-Bot.git
cd Thal-Lemmy-Bot
```

**2. Install dependencies**

```bash
pip install -r requirements.txt
```

**3. Run the bot**

```bash
python bot.py
```
