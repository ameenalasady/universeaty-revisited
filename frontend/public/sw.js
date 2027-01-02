// Shows the notifications about open seats, also while the site is closed.
//
// It must not get a "fetch" handler or a cache: after a deploy people would see an old page,
// and old seats, which is worse than nothing while they are offline.
//
// src/lib/push.ts registers it, with the address of the API as the parameter "api".

const ICON = "/icon-192.png";
const BADGE = "/badge-96.png";

self.addEventListener("install", () => self.skipWaiting());
// Lets a click on a notification use a tab that was open before this was installed
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  // See build_notification() in backend/src/timetable_checker/push_alerts.py
  let message = null;
  try {
    message = event.data.json();
  } catch {
    // Browsers want to see a notification for every message
  }
  const { title = "A seat opened", body, url, tag, time } = message ?? {};
  event.waitUntil(
    self.registration.showNotification(title, {
      body,
      icon: ICON,
      badge: BADGE,
      data: { url },
      ...(time && { timestamp: time }),
      // A later one about the same section replaces the first, and makes a sound again
      ...(tag && { tag, renotify: true }),
    })
  );
});

/** The address to open, which is always one of this site. */
function getOwnUrl(path) {
  try {
    const url = new URL(path, self.location.origin);
    if (url.origin === self.location.origin) return url.href;
  } catch {
    // Not an address
  }
  return `${self.location.origin}/`;
}

async function open(url) {
  // Most recently used first. Only tabs that this worker controls can be sent to an address.
  const [tab] = await self.clients.matchAll({ type: "window" });
  try {
    await tab.focus();
  } catch {
    // There is none, or it was closed just now
    return self.clients.openWindow(url);
  }
  await tab.navigate(url);
}

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(open(getOwnUrl(event.notification.data?.url ?? "/")));
});

// The browser ended the subscription. Without the old one, src/lib/push.ts does this the next
// time the site is open.
self.addEventListener("pushsubscriptionchange", (event) => {
  const old = event.oldSubscription;
  const api = new URL(self.location.href).searchParams.get("api");
  if (!old || !api) return;

  const replace = async () => {
    const subscription =
      event.newSubscription ??
      (await self.registration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: old.options.applicationServerKey,
      }));
    await fetch(`${api}/push/change`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ old_endpoint: old.endpoint, subscription }),
    });
  };
  event.waitUntil(replace());
});
