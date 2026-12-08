# FlairScan

Repère les paris « qui sentent l'info privilégiée » sur Polymarket et Kalshi et envoie une alerte sur le téléphone (ntfy).

- **🕵️ Wallet frais** : portefeuille récent ou peu actif qui mise gros sur une issue improbable
- **💰 Gros pari improbable** : ≥ 25 000 $ sur une issue à ≤ 35 %
- **🚀 Envolée de cote** : +15 pts en 1 h ou +25 pts en 24 h (Polymarket et Kalshi)
- **🎯 Flux Kalshi** : afflux de volume récent sur une issue improbable
- **🏁 Résultat** : les paris suspects (et les portefeuilles suivis) sont suivis jusqu'au verdict

Tourne toutes les 30 min via GitHub Actions. Historique lisible : [alertes.md](alertes.md).

Commandes locales :
```
python3 flairscan.py --hours 24            # rescanner 24 h
python3 flairscan.py --suivre 0xWALLET --nom surnom   # suivre un portefeuille jusqu'au résultat
NTFY_TOPIC=... python3 flairscan.py --test-notif
```
Les seuils sont dans `CONFIG` en haut de `flairscan.py`.
