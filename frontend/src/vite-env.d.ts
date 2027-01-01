/// <reference types="vite/client" />

// Missing from TypeScript's DOM types, and from some browsers
interface CloseWatcher extends EventTarget {
  onclose: (() => void) | null;
  destroy(): void;
}

interface Window {
  CloseWatcher?: new () => CloseWatcher;
}
