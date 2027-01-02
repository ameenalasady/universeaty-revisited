/**
 * Browser notifications on this device. public/sw.js shows them, and the backend sends them
 * for the watches that were added with them turned on.
 */
import { API_BASE_URL, changePushSubscription } from "@/services/api";

/** Whether notifications were last turned on or off here */
const CHOICE_KEY = "universeaty_notifyDevice";
/** The address the backend knows this device by. It is a secret, like a session. */
const ENDPOINT_KEY = "universeaty_pushEndpoint";

const SUBSCRIBE_TIMEOUT_MS = 10_000;

function read(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function save(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
  } catch (e) {
    console.warn("Failed to write to localStorage:", e);
  }
}

// --- What this browser can do ---

/** An iPhone or iPad that can show notifications, but only for sites on its Home Screen */
function needsHomeScreen(): boolean {
  const { userAgent, maxTouchPoints } = navigator;
  // iPads say that they are a Mac
  const isIOS =
    /iPhone|iPad|iPod/.test(userAgent) || (/Macintosh/.test(userAgent) && maxTouchPoints > 1);
  const isOnHomeScreen = (navigator as Navigator & { standalone?: boolean }).standalone;
  if (!isIOS || isOnHomeScreen) return false;
  const version = /(?:OS |Version\/)(\d+)[._](\d+)/.exec(userAgent);
  return !version || Number(version[1]) + Number(version[2]) / 100 >= 16.04;
}

export function getPushSupport(): "yes" | "no" | "home-screen" {
  if ("serviceWorker" in navigator && "PushManager" in window && "Notification" in window) {
    return "yes";
  }
  return needsHomeScreen() ? "home-screen" : "no";
}

export const isPushBlocked = () =>
  getPushSupport() === "yes" && Notification.permission === "denied";

// --- The choice ---

/** Whether new watches notify this device, unless the person changes that */
export const isPushWanted = () =>
  read(CHOICE_KEY) === "on" && getPushSupport() === "yes" && Notification.permission === "granted";

export const rememberPushChoice = (isOn: boolean) => save(CHOICE_KEY, isOn ? "on" : "off");

// --- The subscription ---

function toBytes(base64url: string): Uint8Array {
  const base64 = base64url.replace(/-/g, "+").replace(/_/g, "/");
  return Uint8Array.from(atob(base64), (char) => char.charCodeAt(0));
}

function isForKey(subscription: PushSubscription, key: Uint8Array): boolean {
  const current = subscription.options?.applicationServerKey;
  if (!current) return true; // not known, so it has to do
  const bytes = new Uint8Array(current);
  return bytes.length === key.length && bytes.every((byte, i) => byte === key[i]);
}

async function subscribe(publicKey: string): Promise<PushSubscription> {
  const url = `/sw.js?api=${encodeURIComponent(API_BASE_URL)}`;
  await navigator.serviceWorker.register(url);
  const { pushManager } = await navigator.serviceWorker.ready;

  const key = toBytes(publicKey);
  let subscription = await pushManager.getSubscription();
  if (subscription && !isForKey(subscription, key)) {
    await subscription.unsubscribe();
    subscription = null;
  }
  subscription ??= await pushManager.subscribe({
    userVisibleOnly: true,
    applicationServerKey: key,
  });

  const oldEndpoint = read(ENDPOINT_KEY);
  if (oldEndpoint && oldEndpoint !== subscription.endpoint) {
    try {
      await changePushSubscription(oldEndpoint, subscription);
    } catch (e) {
      console.warn("Failed to replace the old subscription:", e);
      return subscription; // tried again the next time
    }
  }
  save(ENDPOINT_KEY, subscription.endpoint);
  return subscription;
}

/** Subscribes this device unless it is already. Needs the permission. */
export function getSubscription(publicKey: string): Promise<PushSubscription> {
  // Some browsers wait forever if they can't reach their push service
  const timeout = new Promise<never>((_, reject) =>
    setTimeout(() => reject(new Error("No answer from the push service")), SUBSCRIBE_TIMEOUT_MS)
  );
  return Promise.race([subscribe(publicKey), timeout]);
}

/** The subscription this device has, if any. Never makes one. */
export async function findSubscription(): Promise<PushSubscription | null> {
  if (getPushSupport() !== "yes" || Notification.permission !== "granted") return null;
  const registration = await navigator.serviceWorker.getRegistration("/");
  return (await registration?.pushManager.getSubscription()) ?? null;
}

/**
 * Asks for the permission if needed, and subscribes. Call it straight from a click, as Safari
 * ignores it otherwise. Returns false if the person said no.
 */
export async function turnOnPush(publicKey: string): Promise<boolean> {
  if ((await Notification.requestPermission()) !== "granted") return false;
  await getSubscription(publicKey);
  return true;
}

/** Whether the backend knows this device, so that it has to hear about changes */
export const isPushKnown = () => read(ENDPOINT_KEY) !== null && getPushSupport() === "yes";

/** Tells the backend if the browser has another subscription than the last time. */
export async function syncPush(publicKey: string): Promise<void> {
  if (isPushKnown() && Notification.permission === "granted") await getSubscription(publicKey);
}
