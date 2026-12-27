/* BookWorkshop Web Server Mode — IndexedDB Offline Outbox & Emergency Export */
"use strict";

(function () {
  const BW = (window.BW = window.BW || {});
  const DB_NAME = "bookworkshop_outbox_v1";
  const DB_VERSION = 1;
  const STORE_OUTBOX = "outbox";
  const STORE_SNAP = "snapshots";
  const IDB_TIMEOUT_MS = 3000;

  const memOutbox = new Map();
  const memSnaps = new Map();
  let dbPromise = null;
  let persistRequested = false;

  function withTimeout(resolveFn, fallbackValue) {
    let settled = false;
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      resolveFn(fallbackValue);
    }, IDB_TIMEOUT_MS);
    return (value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolveFn(value);
    };
  }

  function hasIndexedDb() {
    return Boolean(typeof indexedDB !== "undefined" && indexedDB && typeof indexedDB.open === "function");
  }

  function openDb() {
    if (!hasIndexedDb()) return Promise.resolve(null);
    if (dbPromise) return dbPromise;
    dbPromise = new Promise((resolve) => {
      const done = withTimeout((db) => {
        if (!db) dbPromise = null;
        resolve(db);
      }, null);
      try {
        const req = indexedDB.open(DB_NAME, DB_VERSION);
        req.onupgradeneeded = () => {
          const db = req.result;
          if (!db.objectStoreNames.contains(STORE_OUTBOX)) {
            db.createObjectStore(STORE_OUTBOX, { keyPath: "scene_id" });
          }
          if (!db.objectStoreNames.contains(STORE_SNAP)) {
            db.createObjectStore(STORE_SNAP, { keyPath: "key" });
          }
        };
        req.onsuccess = () => done(req.result);
        req.onerror = () => done(null);
        req.onblocked = () => done(null);
      } catch (_err) {
        done(null);
      }
    });
    return dbPromise;
  }

  async function saveOutbox(record) {
    if (!record || !record.scene_id) return false;
    const item = {
      ...record,
      scene_id: String(record.scene_id),
      updated_at: Date.now(),
    };
    const db = await openDb();
    if (!db) {
      memOutbox.set(item.scene_id, item);
      return true;
    }
    return new Promise((resolve) => {
      const done = withTimeout(resolve, false);
      const fallback = () => {
        memOutbox.set(item.scene_id, item);
        done(false);
      };
      try {
        const tx = db.transaction(STORE_OUTBOX, "readwrite");
        tx.objectStore(STORE_OUTBOX).put(item);
        tx.oncomplete = () => done(true);
        tx.onerror = fallback;
        tx.onabort = fallback;
      } catch (_err) {
        fallback();
      }
    });
  }

  async function getOutbox(sceneId) {
    const sid = String(sceneId || "");
    if (!sid) return null;
    const db = await openDb();
    if (!db) {
      return memOutbox.has(sid) ? { ...memOutbox.get(sid) } : null;
    }
    return new Promise((resolve) => {
      const fallbackVal = memOutbox.has(sid) ? { ...memOutbox.get(sid) } : null;
      const done = withTimeout(resolve, fallbackVal);
      try {
        const tx = db.transaction(STORE_OUTBOX, "readonly");
        const req = tx.objectStore(STORE_OUTBOX).get(sid);
        req.onsuccess = () => done(req.result || fallbackVal);
        req.onerror = () => done(fallbackVal);
        tx.onabort = () => done(fallbackVal);
      } catch (_err) {
        done(fallbackVal);
      }
    });
  }

  async function deleteOutbox(sceneId) {
    const sid = String(sceneId || "");
    memOutbox.delete(sid);
    if (!sid) return true;
    const db = await openDb();
    if (!db) return true;
    return new Promise((resolve) => {
      const done = withTimeout(resolve, false);
      try {
        const tx = db.transaction(STORE_OUTBOX, "readwrite");
        tx.objectStore(STORE_OUTBOX).delete(sid);
        tx.oncomplete = () => done(true);
        tx.onerror = () => done(false);
        tx.onabort = () => done(false);
      } catch (_err) {
        done(false);
      }
    });
  }

  async function listOutbox() {
    const db = await openDb();
    if (!db) return [...memOutbox.values()];
    return new Promise((resolve) => {
      const done = withTimeout(resolve, [...memOutbox.values()]);
      try {
        const tx = db.transaction(STORE_OUTBOX, "readonly");
        const req = tx.objectStore(STORE_OUTBOX).getAll();
        req.onsuccess = () => done(Array.isArray(req.result) ? req.result : []);
        req.onerror = () => done([...memOutbox.values()]);
        tx.onabort = () => done([...memOutbox.values()]);
      } catch (_err) {
        done([...memOutbox.values()]);
      }
    });
  }

  async function saveSnapshot(key, value) {
    const k = String(key || "");
    if (!k) return false;
    const item = { key: k, value, updated_at: Date.now() };
    const db = await openDb();
    if (!db) {
      memSnaps.set(k, item);
      return true;
    }
    return new Promise((resolve) => {
      const done = withTimeout(resolve, false);
      const fallback = () => {
        memSnaps.set(k, item);
        done(false);
      };
      try {
        const tx = db.transaction(STORE_SNAP, "readwrite");
        tx.objectStore(STORE_SNAP).put(item);
        tx.oncomplete = () => done(true);
        tx.onerror = fallback;
        tx.onabort = fallback;
      } catch (_err) {
        fallback();
      }
    });
  }

  async function getSnapshot(key) {
    const k = String(key || "");
    if (!k) return null;
    const db = await openDb();
    if (!db) {
      return memSnaps.has(k) ? memSnaps.get(k).value : null;
    }
    return new Promise((resolve) => {
      const fallbackVal = memSnaps.has(k) ? memSnaps.get(k).value : null;
      const done = withTimeout(resolve, fallbackVal);
      try {
        const tx = db.transaction(STORE_SNAP, "readonly");
        const req = tx.objectStore(STORE_SNAP).get(k);
        req.onsuccess = () => done(req.result ? req.result.value : fallbackVal);
        req.onerror = () => done(fallbackVal);
        tx.onabort = () => done(fallbackVal);
      } catch (_err) {
        done(fallbackVal);
      }
    });
  }

  async function requestPersistentStorage() {
    if (persistRequested) return true;
    persistRequested = true;
    try {
      if (typeof navigator !== "undefined" && navigator.storage && typeof navigator.storage.persist === "function") {
        return Boolean(await navigator.storage.persist());
      }
    } catch (_err) {
      // Ignore unsupported browsers
    }
    return false;
  }

  function downloadTextFile(filename, text) {
    try {
      if (typeof Blob === "undefined" || typeof URL === "undefined" || typeof document === "undefined") {
        return false;
      }
      const blob = new Blob([String(text ?? "")], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = String(filename || "bookworkshop_backup.md");
      a.style.display = "none";
      document.body.appendChild(a);
      a.click();
      setTimeout(() => {
        try {
          a.remove();
          URL.revokeObjectURL(url);
        } catch (_err) {
          // Ignore cleanup errors
        }
      }, 250);
      return true;
    } catch (_err) {
      return false;
    }
  }

  BW.offline = {
    isSupported: hasIndexedDb,
    saveOutbox,
    getOutbox,
    deleteOutbox,
    listOutbox,
    saveSnapshot,
    getSnapshot,
    requestPersistentStorage,
    downloadTextFile,
  };
})();
