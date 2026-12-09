# Scripts à éxécuter automatiquement au démarrage de la carte

Le script `startup.sh` permet de démarrer le serveur pyro4 et les objets Qick nécessaires en arrière plan.

Pour installer, les scripts, il faut mettre `startup.sh` et `startup.py` dans `/home/xilinx` (Utilisateur par défaut). Cela peut être fait avec SFTP.
```bash
cd endroit_sur_lordinateur_où_sont_startup.sh_et_startup.py
sftp xilinx@pynq.local
put startup.sh
put startup.py
```

Ensuite, il faut préparer une cron job qui va être éxécuter par l'utilisateur `root` à chaque démarrages.
```bash
ssh xilinx@pynq.local
sudo su # Mot de passe "xilinx"
crontab -e # La première fois que cette commande est éxécuter sur une machine, il faut choisir un éditeur de texte. Prendre "nano".
# Écrire sur la dernière ligne: 
# @reboot sleep 20 && /home/xilinx/startup.sh > /home/xilinx/startup.log 2>&1
# Pour quitter et sauvegarder avec nano: ctrl + x, Y, enter
# Le script devrait maintenant être éxécuté automatiquement au démarrage.
```

La sortie du script va être écrite dans `/home/xilinx/startup.log` ce qui permet de débugguer si il y a un problème pour une quelconque raison.
Qick et Pyro4 doivent être installés sur la carte. L'installation doit être fait à partir d'un notebook pour qu'elle soit fait dans le bon environnement virtuel.

## Modification du 2026-12-09 : choix de l'adresse IP

`startup.sh` a été modifié sur la carte le 2026-12-09 (installation qudi, PC du labo). Le fichier de ce dossier
est la copie exacte de la version installée sur la carte ; la version d'avant est gardée, à l'identique, dans
`startup.sh.orig-2026-12-09` (ici et sur la carte, `/home/xilinx/startup.sh.orig-2026-12-09`). Sur la carte,
`/home/xilinx/STARTUP_MODIFIED.txt` le signale aussi.

**Ce qui a changé :** seulement l'adresse donnée au serveur de noms Pyro4 (`pyro4-ns -n <IP>`) et à `startup.py`
(fonction `choose_ip`). Le reste du script, `startup.py`, la tâche cron, qick et le firmware sont inchangés.

| | Adresse choisie |
|---|---|
| Avant | la 2e adresse de `hostname --all-ip-addresses` |
| Après | l'adresse Ethernet `192.168.0.x` (réseau "Instruments", donnée par le serveur DHCP du PC du labo), en l'attendant jusqu'à 90 s ; sans elle, l'ancienne règle après 90 s |

**Pourquoi :** la carte a trois adresses : `192.168.0.2` (Ethernet, DHCP du PC), `192.168.2.99` (adresse fixe de
secours de PYNQ, `eth0:1`) et `192.168.3.1` (réseau USB). Le script démarre 20 s après le démarrage de la carte
(vers 32 s). La réponse DHCP du PC arrive vers 31-33 s : par le commutateur Ethernet, environ 20 s après que le
lien soit monté (le commutateur bloque un nouveau port) ; en câble direct, le PC perd aussi son lien à chaque
redémarrage de la carte et son serveur DHCP met autant de temps à se remettre à l'écoute. Quand la réponse
arrivait après le script, la 2e adresse était `192.168.3.1` : le serveur écoutait sur le réseau USB et le PC
(`192.168.0.1`) ne trouvait pas la carte (qudi : `No QICK board found at 192.168.0.2:8888`). Mesuré le
2026-12-09 dans le journal de la carte (`journalctl -b -o short-monotonic`) : lien à 12,7 s, `DHCPACK` à 33,2 s
(commutateur) et à 31,9 s (câble direct), script à environ 32 s.

**Vérifier :** `startup.log` contient la ligne `choose_ip: 192.168.0.2 after N s`, et
`pgrep -af pyro4-ns` montre `-n 192.168.0.2`.

**Revenir en arrière** (sur la carte, utilisateur `xilinx`) :
```bash
cp /home/xilinx/startup.sh.orig-2026-12-09 /home/xilinx/startup.sh
rm /home/xilinx/STARTUP_MODIFIED.txt
sudo reboot
```
et dans ce dépôt, `git revert` du commit de cette modification.

**Fins de ligne :** le script est exécuté par `/bin/sh` (dash) et ne doit contenir que des fins de ligne Unix.
`.gitattributes` force `eol=lf` pour les scripts de ce dossier : la copie de travail peut être envoyée telle
quelle par SFTP, même avec `core.autocrlf=true` sous Windows.
