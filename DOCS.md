# Doorbell Sounds

Change the button sound of a Reolink D340W running the verified-audio firmware, from the Home Assistant sidebar.

1. Fill in each doorbell's IP address, username and password in the **Configuration** tab, then start the add-on.
2. Open **Doorbell Sounds** in the sidebar. Press **Firmware check** – you should see "Verified-audio firmware found".
3. Add sounds (files or text to speech) and send them. Every change is backed up and verified byte-for-byte first.

If the Mosquitto broker add-on is installed, each doorbell appears as an MQTT device with a **Sound** select,
**Active sound** and **Last result** sensors, **Check / Undo / Redo** buttons and a **Schedule** switch.

Audio files under `/media` can be used from the CLI inside the add-on; backups and the library live in the add-on's data.
The schedule is edited in the web UI and kept across restarts.
