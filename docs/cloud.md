# TeachOS στο cloud (Netcup VPS, Ubuntu)

Ο server τρέχει το TeachOS με τον Caddy μπροστά (HTTPS με Let's Encrypt, αυτόματα).
Ο Caddy στέλνει τα αιτήματα του Claude (/mcp, /authorize, /token, /register, /revoke,
/.well-known, /claude/login) και τους συνδέσμους λήψης (/d) στη θύρα 8001 και όλα τα άλλα
στην εφαρμογή (θύρα 8000). Και οι δύο θύρες ακούνε μόνο τοπικά.

- Κώδικας: /opt/teachos, δεδομένα: /var/lib/teachos/data (χρήστης teachos)
- Κωδικοί (Google, Gmail, DuckDNS, backup): /var/lib/teachos/data/.secrets.json (0600)
- Υπηρεσία: `systemctl status teachos`, logs: `journalctl -u teachos -n 100`
- Εντολές: `teachos <εντολή>` (π.χ. `teachos backup`, `teachos 2fa-off`)
- Ενημέρωση: `bash /opt/teachos/scripts/server-update.sh /root/teachos-vimaNN.zip`

## Μεταφορά από τον υπολογιστή του σπιτιού
1. Σταμάτημα στο σπίτι: `Stop-ScheduledTask -TaskName TeachOS; Disable-ScheduledTask -TaskName TeachOS`
2. Πακέτο: `uv run teachos export-bundle` (κρυπτογραφημένο με κωδικό που διαλέγεις)
3. Ανέβασμα: `scp teachos-vima18.zip <πακέτο> root@<IP>:/root/`
4. Στον server: `python3 -m zipfile -e teachos-vima18.zip .` και
   `bash teachos/scripts/server-install.sh my-teachos.duckdns.org /root/<πακέτο>`

Μετά τη μεταφορά: ενεργοποίηση 2FA (εικονίδιο λουκέτου), ξανά ειδοποιήσεις στο κινητό
(η διεύθυνση άλλαξε), αφαίρεση του port forwarding από το router του σπιτιού.

Περιορισμός: η αρχική σύνδεση με Google (OAuth) θέλει browser στο ίδιο μηχάνημα. Το token
μεταφέρεται και ανανεώνεται μόνο του. Αν ποτέ χρειαστεί νέα σύνδεση, γίνεται σε PC και
μεταφέρεται με νέο πακέτο.
