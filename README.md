# Home server stack

A self-hosted notes-and-reminders server built on a spare PC. It turns messages, email, calendar events and habits into notes in an Obsidian vault, and sends reminders to a phone.

## Parts

- **ntfy**: self-hosted push notifications
- **cloudflared**: a Cloudflare Tunnel, so no router ports are open
- **SilverBullet**: a web editor for part of the vault
- **bridge**: turns ntfy messages into vault notes
- **mailin**: email into the vault, from allowed senders only
- **drop / review**: an upload page with a CAPTCHA and a review queue
- **control**: a one-tap web control page
- **habits** and **calendar**: reminders read from vault notes
- **icloud**: a read-only importer, one vault note per calendar event

## Design notes

- Rootless Docker under a dedicated account with no sudo.
- Containers sit on an internal-only network by default. Only those that need the internet join a separate egress network, and none publish host ports.
- Third-party images are pinned by digest, and secrets live in untracked env files.
- Hostnames and addresses in this repo are placeholders (`example.com`, `192.0.2.x`).

This is a personal project shared to show the design, not a one-command installer. Built on Ubuntu 24.04.

Licensed under the MIT License.
