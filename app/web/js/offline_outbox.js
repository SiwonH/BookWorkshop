/* BookWorkshop Web Server Mode — IndexedDB Offline Outbox & Emergency Export */
"use strict";

(function () {
  const BW = (window.BW = window.BW || {});
  const DB_NAME = "bookworkshop_outbox_v1";
  const DB_VERSION = 1;
  const STORE_OUTBOX = "outbox";
  const STORE_SNAP = "snapshots";

  const memOutbox = new Map();
  const memSnaps = new Map();
  let dbPromise = null;
  let persistRequested = false;

  function hasIndexedDb() {
    return Boolean(typeof indexedDB !== "undefined" && indexedDB && typeof indexedDB.open === "function");
  }

  function openDb() {
    if (!hasIndexedDb()) return Promise.resolve(null);
    if (dbPromise) return dbPromise;
    dbPromise = new Promise((resolve) => {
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
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => resolve(null);
        req.onblocked = () => resolve(null);
      } catch (_err) {
        resolve(null);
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
      try {
        const tx = db.transaction(STORE_OUTBOX, "readwrite");
        tx.objectStore(STORE_OUTBOX).put(item);
        tx.oncomplete = () => resolve(true);
        tx.onerror = () => {
          memOutbox.set(item.scene_id, item);
          resolve(false);
        };
      } catch (_err) {
        memOutbox.set(item.scene_id, item);
        resolve(false);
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
      try {
        const tx = db.transaction(STORE_OUTBOX, "readonly");
        const req = tx.objectStore(STORE_OUTBOX).get(sid);
        req.onsuccess = () => resolve(req.result || (memOutbox.has(sid) ? { ...memOutbox.get(sid) } : null));
        req.onerror = () => resolve(memOutbox.has(sid) ? { ...memOutbox.get(sid) } : null);
      } catch (_err) {
        resolve(memOutbox.has(sid) ? { ...memOutbox.get(sid) } : null);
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
      try {
        const tx = db.transaction(STORE_OUTBOX, "readwrite");
        tx.objectStore(STORE_OUTBOX).delete(sid);
        tx.oncomplete = () => resolve(true);
        tx.onerror = () => resolve(false);
      } catch (_err) {
        resolve(false);
      }
    });
  }

  async function listOutbox() {
    const db = await openDb();
    if (!db) return [...memOutbox.values()];
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(STORE_OUTBOX, "readonly");
        const req = tx.objectStore(STORE_OUTBOX).getAll();
        req.onsuccess = () => resolve(Array.isArray(req.result) ? req.result : []);
        req.onerror = () => resolve([...memOutbox.values()]);
      } catch (_err) {
        resolve([...memOutbox.values()]);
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
      try {
        const tx = db.transaction(STORE_SNAP, "readwrite");
        tx.objectStore(STORE_SNAP).put(item);
        tx.oncomplete = () => resolve(true);
        tx.onerror = () => {
          memSnaps.set(k, item);
          resolve(false);
        };
      } catch (_err) {
        memSnaps.set(k, item);
        resolve(false);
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
      try {
        const tx = db.transaction(STORE_SNAP, "readonly");
        const req = tx.objectStore(STORE_SNAP).get(k);
        req.onsuccess = () => resolve(req.result ? req.result.value : (memSnaps.has(k) ? memSnaps.get(k).value : null));
        req.onerror = () => resolve(memSnaps.has(k) ? memSnaps.get(k).value : null);
      } catch (_err) {
        resolve(memSnaps.has(k) ? memSnaps.get(k).value : null);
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
