import * as Y from "yjs";
import { basicSetup } from "codemirror";
import { EditorView, keymap } from "@codemirror/view";
import { StreamLanguage } from "@codemirror/language";
import { stex } from "@codemirror/legacy-modes/mode/stex";
import { yCollab } from "y-codemirror.next";
import {
  Awareness,
  applyAwarenessUpdate,
  encodeAwarenessUpdate,
} from "y-protocols/awareness";

function bytesToBase64(bytes) {
  let binary = "";
  const chunkSize = 0x8000;
  for (let i = 0; i < bytes.length; i += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
  }
  return btoa(binary);
}

function base64ToBytes(value) {
  const binary = atob(value);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

async function readJson(response) {
  const data = await response.json().catch(() => ({}));
  if (!response.ok || data.ok === false) {
    throw new Error(data.error || `HTTP ${response.status}`);
  }
  return data;
}

function createEditor(options) {
  const ydoc = new Y.Doc();
  const ytext = ydoc.getText("content");
  const awareness = new Awareness(ydoc);
  const user = { name: options.nickname, color: options.color || "#3498db" };
  awareness.setLocalStateField("user", user);

  let eventSource = null;
  let pendingWrites = 0;
  let writeChain = Promise.resolve();
  let connected = !options.storedName;
  let destroyed = false;
  const deferredUpdates = [];
  let awarenessDirty = false;

  const setSaveState = (state, message) => {
    if (options.onSaveState) options.onSaveState(state, message, pendingWrites);
  };

  const enqueue = (payload) => {
    pendingWrites += 1;
    setSaveState("saving", "正在同步");
    writeChain = writeChain
      .catch(() => {})
      .then(() => fetch(options.updateUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ file: options.storedName, sid: options.sid, ...payload }),
      }))
      .then(readJson)
      .then((data) => {
        pendingWrites -= 1;
        setSaveState(pendingWrites ? "saving" : "saved", pendingWrites ? "正在同步" : "已保存");
        return data;
      })
      .catch((error) => {
        pendingWrites = Math.max(0, pendingWrites - 1);
        setSaveState("error", `同步失败：${error.message}`);
        throw error;
      });
    return writeChain;
  };

  ydoc.on("update", (update, origin) => {
    if (!options.storedName || origin === "server") return;
    if (!connected) {
      deferredUpdates.push(update);
      return;
    }
    enqueue({ type: "yjs_update", update: bytesToBase64(update) }).catch(() => {});
  });

  awareness.on("update", ({ added, updated, removed }, origin) => {
    if (!options.storedName || origin === "server") return;
    const clients = added.concat(updated, removed);
    if (!clients.length) return;
    if (!connected) {
      awarenessDirty = true;
      return;
    }
    enqueue({
      type: "awareness",
      awareness: bytesToBase64(encodeAwarenessUpdate(awareness, clients)),
    }).catch(() => {});
  });

  const extensions = [
    basicSetup,
    StreamLanguage.define(stex),
    EditorView.lineWrapping,
    EditorView.theme({
      "&": { height: "100%", backgroundColor: "#1e1e1e", color: "#d4d4d4" },
      ".cm-scroller": { overflow: "auto", fontFamily: "'Cascadia Code','Consolas','Microsoft YaHei',monospace" },
      ".cm-gutters": { backgroundColor: "#252526", color: "#858585", border: "none" },
      ".cm-activeLine, .cm-activeLineGutter": { backgroundColor: "#2a2d2e" },
      ".cm-content": { caretColor: "#ffffff", padding: "10px 0" },
      ".cm-selectionBackground": { backgroundColor: "#264f78 !important" },
    }, { dark: true }),
    yCollab(ytext, awareness),
    keymap.of([{
      key: "Mod-Enter",
      run: () => { options.onCompile?.(); return true; },
    }]),
  ];

  const view = new EditorView({ parent: options.parent, extensions });

  if (!options.storedName && options.initialContent) {
    ydoc.transact(() => ytext.insert(0, options.initialContent), "server");
  }

  function applyServerUpdate(encoded) {
    if (encoded) Y.applyUpdate(ydoc, base64ToBytes(encoded), "server");
  }

  if (options.storedName) {
    const url = `${options.streamUrl}?file=${encodeURIComponent(options.storedName)}&sid=${encodeURIComponent(options.sid)}`;
    eventSource = new EventSource(url);
    eventSource.addEventListener("init", (event) => {
      const data = JSON.parse(event.data);
      applyServerUpdate(data.update);
      for (const update of data.awareness || []) {
        applyAwarenessUpdate(awareness, base64ToBytes(update), "server");
      }
      awareness.setLocalStateField("user", { name: options.nickname, color: data.color || user.color });
      connected = true;
      for (const update of deferredUpdates.splice(0)) {
        enqueue({ type: "yjs_update", update: bytesToBase64(update) }).catch(() => {});
      }
      if (awarenessDirty) {
        awarenessDirty = false;
        enqueue({
          type: "awareness",
          awareness: bytesToBase64(encodeAwarenessUpdate(awareness, [awareness.clientID])),
        }).catch(() => {});
      }
      setSaveState("saved", "已连接");
      options.onUsers?.(data.users || []);
      if (data.pdf_url) options.onPdf?.(data.pdf_url);
    });
    eventSource.addEventListener("yjs_update", (event) => {
      applyServerUpdate(JSON.parse(event.data).update);
    });
    eventSource.addEventListener("awareness", (event) => {
      const data = JSON.parse(event.data);
      if (data.awareness) applyAwarenessUpdate(awareness, base64ToBytes(data.awareness), "server");
    });
    eventSource.addEventListener("users", (event) => options.onUsers?.(JSON.parse(event.data).users || []));
    eventSource.addEventListener("pdf_ready", (event) => options.onPdf?.(JSON.parse(event.data).pdf_url));
    eventSource.addEventListener("compile_status", (event) => options.onCompileState?.(JSON.parse(event.data)));
    eventSource.addEventListener("compile_error", (event) => options.onCompileState?.({ status: "error", ...JSON.parse(event.data) }));
    eventSource.addEventListener("history", () => options.onHistoryChanged?.());
    eventSource.onerror = () => {
      connected = false;
      setSaveState("offline", "连接中断，正在重连");
    };
  }

  async function flush() {
    await writeChain;
    if (!connected && options.storedName) throw new Error("协作连接尚未建立");
  }

  async function compile() {
    await flush();
    const response = await fetch(options.updateUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ file: options.storedName, sid: options.sid, type: "force_compile" }),
    });
    return readJson(response);
  }

  function destroy() {
    if (destroyed) return;
    destroyed = true;
    eventSource?.close();
    const body = new Blob([JSON.stringify({ file: options.storedName, sid: options.sid })], { type: "application/json" });
    if (options.storedName) navigator.sendBeacon(options.leaveUrl, body);
    awareness.destroy();
    view.destroy();
    ydoc.destroy();
  }

  return { view, ydoc, ytext, awareness, flush, compile, destroy, getText: () => ytext.toString() };
}

window.CollabEditor = { create: createEditor };
