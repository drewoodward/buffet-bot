# Installing the timers

    mkdir -p ~/.config/systemd/user
    cp ~/buffet-bot/systemd/* ~/.config/systemd/user/
    systemctl --user daemon-reload

    systemctl --user enable --now tradingview-cdp.service
    systemctl --user enable --now buffet-bot-morning.timer    # 10:00 ET
    systemctl --user enable --now buffet-bot-preclose.timer   # 15:30 ET
    systemctl --user enable --now buffet-bot-watch.timer      # stops, every 5 min
    systemctl --user enable --now buffet-bot-chat.service     # Telegram chat

    # Without this, user services die when you log out. A headless mini PC is
    # logged out almost always, so this line is not optional.
    loginctl enable-linger $USER

**Only one host may run these.** Before enabling them on a new host, disable them
on the old one. Two live hosts place duplicate orders, and Telegram hands each
message to only one of the two chat listeners. On the old host:

    systemctl --user disable --now $(systemctl --user list-unit-files 'buffet-bot*' \
      --state=enabled --no-legend | awk '{print $1}')

A host set up before 15 Dec 2026 has timers for the old four-cycle schedule
(premarket, alpha, intraday, postclose). That command turns those off too.

Check the schedule, and that the timezone resolved the way you expect:

    systemctl --user list-timers 'buffet-bot*'

Run one by hand without waiting for its timer:

    systemctl --user start buffet-bot@morning.service
    journalctl --user -u buffet-bot@morning.service -f

Or bypass systemd entirely:

    cd ~/buffet-bot && ./run-cycle.sh morning

## Check the chromium binary name

The unit runs `/snap/bin/chromium`, Ubuntu's snap, headless, with its profile in
`~/snap/chromium/common/tv-profile`. On a distro without snap, edit
`tradingview-cdp.service` to the real binary (`which chromium chromium-browser`)
or the service will restart-loop forever.

## Mount the NAS inbox

The bot reads the Alpha Report from the folder in `config.json -> alpha_inbox`
(default `/mnt/buffet-inbox`). Mount it read-only from `/etc/fstab`. For a Windows
(SMB) share:

    sudo apt install cifs-utils
    sudo mkdir -p /mnt/buffet-inbox
    sudo install -m 600 /dev/null /etc/buffet-nas.cred
    sudoedit /etc/buffet-nas.cred      # two lines: username=...  password=...

    # /etc/fstab, one line (write a space in the share name as \040)
    //<nas-ip>/<share>/<folder> /mnt/buffet-inbox cifs ro,credentials=/etc/buffet-nas.cred,uid=1000,nofail,_netdev,x-systemd.automount 0 0

    sudo systemctl daemon-reload && sudo systemctl restart remote-fs.target

For an NFS export, install `nfs-common` instead, skip the credentials file, and use:

    <nas-ip>:/<export>/<folder> /mnt/buffet-inbox nfs ro,soft,nofail,_netdev,x-systemd.automount 0 0

`x-systemd.automount` remounts it on the next read after the NAS reboots. Then check
it. This should list your files, and `"ok": false` means the mount isn't working:

    python3 ~/buffet-bot/lib/alpha.py scan
