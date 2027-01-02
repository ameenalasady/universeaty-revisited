# Browser notification setup

Universeaty can show a notification on phones and computers when a seat opens, also while the site is closed. It is free, needs no account, and works while emails are paused. Until it is set up, the site shows nothing about it.

## Turn it on

Run this once in `backend/`. It adds a new key to `.env`, unless there is one already:

```sh
grep -q '^VAPID_PRIVATE_KEY=' .env || printf '\nVAPID_PRIVATE_KEY=%s\n' "$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '=')" >> .env
```

Then restart the backend. The log says `Browser notifications are on.`, or that the key isn't valid.

Keep the key secret, and keep it: browsers only accept notifications from the key they subscribed with. With a new one, a device gets none until it opens the site again.

To turn it off, remove the line and restart. Emails and texts don't change.

## How it works

- "Notify this device" in the Watch popup links the browser to the watches it adds from then on. On the Manage page it links or unlinks the browser for all active watches of the signed-in address.
- Typing an address isn't enough to get its alerts. If a section is already watched with that address, adding it again doesn't link the browser. Only the Manage page does, after signing in with the emailed code.
- A watch that ended and is added again starts without its earlier devices. A watch has at most 5 devices, and a sixth replaces the oldest.
- The notification is sent as soon as the open seat is seen, without waiting for the email. Each watch notifies a device once, until it is added again there.
- Sections that are found open in the same check are one notification.
- If the push service is busy or can't be reached, there are up to 3 more tries within 10 minutes. If it doesn't answer, the notification may have arrived, so it isn't repeated.
- Cancelling a watch, the stop link in the emails and turning it off all delete the link. A browser without links is deleted too, and so is one that its push service doesn't know any more.
- Only the push services of Google, Mozilla, Apple and Microsoft are contacted. `web_push.py` has the list.

On an iPhone or iPad this works from iOS 16.4, and only after the site was added to the Home Screen.

## Delete all devices

While it is turned off:

```sh
sqlite3 data/course_watches.db "DELETE FROM push_watches; DELETE FROM push_devices;"
```
