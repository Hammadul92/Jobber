import { isFulfilled } from "@reduxjs/toolkit";
import { TAG_TYPES } from "./apis/tags";

// Keeps other open tabs of the app current. A change saved in one tab (an
// invoice deleted, a quote signed) refreshes the lists already loaded in the
// others; a tab in the background refreshes when it is shown again.
const CHANNEL_NAME = "contractorz-data-changed";

export function createCrossTabSync(api) {
  if (typeof window === "undefined" || typeof BroadcastChannel === "undefined") {
    return () => (next) => (action) => next(action);
  }

  const channel = new BroadcastChannel(CHANNEL_NAME);
  let dispatch = null;
  let stale = false;

  const refresh = () => {
    stale = false;
    dispatch?.(api.util.invalidateTags(TAG_TYPES));
  };

  channel.onmessage = () => {
    if (document.hidden) stale = true;
    else refresh();
  };
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && stale) refresh();
  });

  return (store) => {
    dispatch = store.dispatch;
    return (next) => (action) => {
      const result = next(action);
      if (
        isFulfilled(action) &&
        action.type.startsWith(`${api.reducerPath}/`) &&
        action.meta?.arg?.type === "mutation"
      ) {
        channel.postMessage(action.meta.arg.endpointName);
      }
      return result;
    };
  };
}
