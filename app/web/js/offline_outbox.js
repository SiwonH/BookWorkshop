/* BookWorkshop Offline Cache — Local Disk Outbox & Snapshots (via Python RemoteCacheStore) */
"use strict";

(function () {
  const BW = (window.BW = window.BW || {});
  const STORE_OUTBOX = "outbox";
  const STORE_SNAP = "snapshots";

  const memOutbox = new Map();
  const memSnaps = new Map();
  let persistRequested = false;

  function canUseNativeCache() {
    return Boolean(BW.api && typeof BW.api.callApi === "function");
  }

  async function saveOutbox(record) {
    if (!record || !record.scene_id) return false;
    const item = {
      ...record,
      scene_id: String(record.scene_id),
      updated_at: Date.now(),
    };
    memOutbox.set(item.scene_id, item);
    if (!canUseNativeCache()) return true;
    try {
      const res = await BW.api.callApi("remote_cache_put", STORE_OUTBOX, item.scene_id, item);
      return Boolean(res && res.ok);
    } catch (_err) {
      return false;
    }
  }

  async function getOutbox(sceneId) {
    const sid = String(sceneId || "");
    if (!sid) return null;
    if (canUseNativeCache()) {
      try {
        const res = await BW.api.callApi("remote_cache_get", STORE_OUTBOX, sid);
        if (res && res.ok && res.value && typeof res.value === "object") {
          memOutbox.set(sid, res.value);
          return { ...res.value };
        }
      } catch (_err) {
        // Fall back to in-memory copy below
      }
    }
    return memOutbox.has(sid) ? { ...memOutbox.get(sid) } : null;
  }

  async function deleteOutbox(sceneId) {
    const sid = String(sceneId || "");
    memOutbox.delete(sid);
    if (!sid || !canUseNativeCache()) return true;
    try {
      const res = await BW.api.callApi("remote_cache_delete", STORE_OUTBOX, sid);
      return Boolean(res && res.ok);
    } catch (_err) {
      return false;
    }
  }

  async function listOutbox() {
    if (canUseNativeCache()) {
      try {
        const res = await BW.api.callApi("remote_cache_list", STORE_OUTBOX);
        if (res && res.ok && Array.isArray(res.items)) {
          return res.items;
        }
      } catch (_err) {
        // Fall back to in-memory copy below
      }
    }
    return [...memOutbox.values()];
  }

  function snapshotsEquivalent(a, b) {
    if (a === b) return true;
    if (!a || !b || typeof a !== "object" || typeof b !== "object") return false;
    if (!a.document || !b.document) return false;
    if (Number(a.document.revision ?? -1) !== Number(b.document.revision ?? -1)) return false;
    if (Number(a.document.disk_revision ?? -1) !== Number(b.document.disk_revision ?? -1)) return false;
    if (String(a.document.content ?? "") !== String(b.document.content ?? "")) return false;
    if (String(a.meta?.scene?.title ?? "") !== String(b.meta?.scene?.title ?? "")) return false;
    try {
      return JSON.stringify(a.indents || []) === JSON.stringify(b.indents || []);
    } catch (_err) {
      return false;
    }
  }

  function getCachedSnapshotSync(key) {
    const k = String(key || "");
    if (!k) return null;
    return memSnaps.has(k) ? memSnaps.get(k).value : null;
  }

  async function saveSnapshot(key, value) {
    const k = String(key || "");
    if (!k) return false;
    const prev = memSnaps.has(k) ? memSnaps.get(k).value : null;
    if (prev && snapshotsEquivalent(prev, value)) return true;
    const item = { key: k, value, updated_at: Date.now() };
    memSnaps.set(k, item);
    if (!canUseNativeCache()) return true;
    try {
      const res = await BW.api.callApi("remote_cache_put", STORE_SNAP, k, item);
      return Boolean(res && res.ok);
    } catch (_err) {
      return false;
    }
  }

  async function getSnapshot(key) {
    const k = String(key || "");
    if (!k) return null;
    if (canUseNativeCache()) {
      try {
        const res = await BW.api.callApi("remote_cache_get", STORE_SNAP, k);
        if (res && res.ok && res.value && typeof res.value === "object") {
          memSnaps.set(k, res.value);
          return res.value.value;
        }
      } catch (_err) {
        // Fall back to in-memory copy below
      }
    }
    return memSnaps.has(k) ? memSnaps.get(k).value : null;
  }

  async function requestPersistentStorage() {
    if (persistRequested) return true;
    persistRequested = true;
    return true;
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
    isSupported: () => true,
    saveOutbox,
    getOutbox,
    deleteOutbox,
    listOutbox,
    saveSnapshot,
    getSnapshot,
    getCachedSnapshotSync,
    requestPersistentStorage,
    downloadTextFile,
  };
})();
