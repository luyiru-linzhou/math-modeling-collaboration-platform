const path = require("path");
const fs = require("fs");
const { chromium } = require("playwright");

const BASE_URL = process.env.AI_HUB_TEST_URL || "http://127.0.0.1:8501";
const ARTIFACT_DIR = process.env.AI_HUB_ARTIFACT_DIR || path.join(__dirname, "artifacts");
const BROWSER_CHANNEL = process.env.AI_HUB_BROWSER_CHANNEL || "chrome";

async function login(page, password, nickname) {
  await page.goto(BASE_URL, { waitUntil: "domcontentloaded" });
  await page.locator("#pwd").fill(password);
  await Promise.all([
    page.waitForURL(`${BASE_URL}/`),
    page.locator('form[action="/login"] button').click(),
  ]);
  const form = page.locator('form[action="/api/nickname"]');
  await form.locator('input[name="nickname"]').fill(nickname);
  await Promise.all([page.waitForURL(/toast=/), form.locator("button").click()]);
}

async function waitForSharedText(pages, predicate, timeout = 15000) {
  try {
    await Promise.all(pages.map((page) => page.waitForFunction(predicate, null, { timeout })));
  } catch (error) {
    const states = await Promise.all(pages.map(async (page) => {
      const cookies = await page.context().cookies(BASE_URL);
      const state = await page.evaluate(() => ({
        url: location.href,
        title: document.title,
        bundleLoaded: Boolean(window.CollabEditor),
        editorReady: Boolean(window.collab),
        text: window.collab?.getText?.() || "",
        saveStatus: document.querySelector("#saveStatus")?.textContent || "",
      })).catch((evaluationError) => ({ evaluationError: evaluationError.message }));
      return {
        ...state,
        hasAuthCookie: cookies.some((cookie) => cookie.name === "auth_token"),
        pageErrors: page.__pageErrors || [],
        streamEvents: page.__streamEvents || [],
      };
    }));
    throw new Error(`${error.message}\nEditor states: ${JSON.stringify(states, null, 2)}`);
  }
}

(async () => {
  fs.mkdirSync(ARTIFACT_DIR, { recursive: true });
  const browser = await chromium.launch({ headless: true, channel: BROWSER_CHANNEL });
  const contexts = await Promise.all([
    browser.newContext({ viewport: { width: 1440, height: 900 } }),
    browser.newContext({ viewport: { width: 1365, height: 820 } }),
    browser.newContext({ viewport: { width: 1280, height: 800 } }),
  ]);
  const pages = await Promise.all(contexts.map((context) => context.newPage()));
  pages.forEach((page) => {
    page.__pageErrors = [];
    page.__streamEvents = [];
    page.on("pageerror", (error) => page.__pageErrors.push(error.message));
    page.on("response", (response) => {
      if (response.url().includes("/api/editor/stream")) {
        page.__streamEvents.push({ type: "response", status: response.status(), url: response.url() });
      }
    });
    page.on("requestfailed", (request) => {
      if (request.url().includes("/api/editor/stream")) {
        page.__streamEvents.push({ type: "failed", error: request.failure()?.errorText || "unknown", url: request.url() });
      }
    });
  });
  const [admin, memberB, memberC] = pages;
  let storedName = "";
  const results = {};

  try {
    await Promise.all([
      login(admin, "admin2024", "E2E_A"),
      login(memberB, "math2024", "E2E_B"),
      login(memberC, "math2024", "E2E_C"),
    ]);

    storedName = await admin.evaluate(async () => {
      const response = await fetch("/api/tex-save", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          filename: `e2e_${Date.now()}.tex`,
          question: "general",
          content: "\\documentclass{ctexart}\n\\begin{document}\nBASE\n\\end{document}\n",
        }),
      });
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error(data.error || "create failed");
      return data.stored_name;
    });

    await Promise.all(pages.map((page) => page.goto(`${BASE_URL}/editor?file=${encodeURIComponent(storedName)}`, { waitUntil: "domcontentloaded", timeout: 120000 })));
    await waitForSharedText(pages, () => window.collab && window.collab.getText().includes("BASE"), 30000);
    await Promise.all(pages.map((page) => page.waitForFunction(() => document.querySelector("#sbUsers").textContent.includes("3 人"), null, { timeout: 15000 })));
    results.presence = true;

    await Promise.all([
      admin.evaluate(() => window.collab.view.dispatch({ changes: { from: window.collab.getText().indexOf("BASE"), insert: "A_TOKEN\n" } })),
      memberB.evaluate(() => window.collab.view.dispatch({ changes: { from: window.collab.getText().indexOf("BASE") + 4, insert: "\nB_TOKEN" } })),
      memberC.evaluate(() => window.collab.view.dispatch({ changes: { from: window.collab.getText().lastIndexOf("\\end"), insert: "C_TOKEN\n" } })),
    ]);
    await waitForSharedText(pages, () => {
      const text = window.collab.getText();
      return text.includes("A_TOKEN") && text.includes("B_TOKEN") && text.includes("C_TOKEN");
    });
    results.concurrentMerge = true;

    await Promise.all(pages.map((page) => page.evaluate(() => window.collab.flush())));
    await memberB.goto(BASE_URL, { waitUntil: "domcontentloaded" });
    await admin.waitForFunction(() => document.querySelector("#sbUsers").textContent.includes("2 人"));
    await admin.evaluate(() => window.collab.view.dispatch({ changes: { from: window.collab.getText().lastIndexOf("\\end"), insert: "ONLINE_TOKEN\n" } }));
    await memberC.waitForFunction(() => window.collab.getText().includes("ONLINE_TOKEN"));
    await memberB.goto(`${BASE_URL}/editor?file=${encodeURIComponent(storedName)}`, { waitUntil: "domcontentloaded", timeout: 120000 });
    await waitForSharedText(pages, () => {
      const text = window.collab.getText();
      return text.includes("ONLINE_TOKEN");
    }, 30000);
    await Promise.all(pages.map((page) => page.waitForFunction(() => document.querySelector("#sbUsers").textContent.includes("3 人"))));
    results.reconnectMerge = true;

    await admin.evaluate(() => {
      window.collab.view.focus();
      window.collab.view.dispatch({ selection: { anchor: 0, head: 8 }, scrollIntoView: true });
    });
    await memberB.waitForSelector(".cm-ySelection, .cm-ySelectionCaret", { timeout: 10000 });
    results.remoteSelection = true;

    const desktopEditorBefore = await admin.locator(".editor-pane").boundingBox();
    const desktopPreviewBefore = await admin.locator(".preview-pane").boundingBox();
    const desktopResizer = admin.locator("#paneResizer");
    const desktopResizerBox = await desktopResizer.boundingBox();
    if (!desktopEditorBefore || !desktopPreviewBefore || !desktopResizerBox) throw new Error("desktop split panes are missing");
    await admin.mouse.move(desktopResizerBox.x + desktopResizerBox.width / 2, desktopResizerBox.y + desktopResizerBox.height / 2);
    await admin.mouse.down();
    await admin.mouse.move(desktopResizerBox.x + 150, desktopResizerBox.y + desktopResizerBox.height / 2, { steps: 8 });
    await admin.mouse.up();
    const desktopEditorAfter = await admin.locator(".editor-pane").boundingBox();
    const desktopPreviewAfter = await admin.locator(".preview-pane").boundingBox();
    if (!desktopEditorAfter || !desktopPreviewAfter
        || desktopEditorAfter.width <= desktopEditorBefore.width + 100
        || desktopPreviewAfter.width >= desktopPreviewBefore.width - 100) {
      throw new Error("desktop split drag did not resize both panes");
    }
    const desktopStoredRatio = await admin.evaluate(() => localStorage.getItem("aiHub.editorSplit.desktop"));
    if (!desktopStoredRatio || Number(desktopStoredRatio) <= 50) throw new Error("desktop split ratio was not persisted");
    await desktopResizer.dblclick();
    await admin.waitForFunction(() => document.querySelector("#paneResizer").getAttribute("aria-valuenow") === "50");
    results.resizableSplitDesktop = true;

    await admin.locator('button[title="版本历史"]').click();
    await admin.waitForSelector(".revision-item", { timeout: 10000 });
    await admin.waitForFunction(() => {
      const rect = document.querySelector("#historyDrawer")?.getBoundingClientRect();
      return rect && Math.abs(rect.right - window.innerWidth) < 1;
    });
    const restoreBox = await admin.locator(".revision-item button").first().boundingBox();
    if (!restoreBox || restoreBox.x < 0 || restoreBox.x + restoreBox.width > admin.viewportSize().width) {
      throw new Error("history restore button is outside the viewport");
    }
    await admin.screenshot({ path: path.join(ARTIFACT_DIR, "editor-history-desktop.png"), fullPage: true });
    results.historyVisible = true;

    const pdfBeforeRestore = await admin.locator("#pdfFrame").getAttribute("src");
    admin.once("dialog", (dialog) => dialog.accept());
    await admin.locator(".revision-item button").last().click();
    await waitForSharedText(pages, () => {
      const text = window.collab.getText();
      return text.includes("BASE") && !text.includes("A_TOKEN") && !text.includes("B_TOKEN") && !text.includes("C_TOKEN")
        && !text.includes("ONLINE_TOKEN");
    }, 20000);
    results.historyRestore = true;

    await admin.waitForFunction((previousSrc) => {
      const src = document.querySelector("#pdfFrame").getAttribute("src") || "";
      return src !== previousSrc && src.includes("&ts=");
    }, pdfBeforeRestore, { timeout: 120000 });
    await admin.waitForFunction(() => document.querySelector("#compileLabel").textContent === "编译完成", null, { timeout: 120000 });
    const pdfSrc = await admin.locator("#pdfFrame").getAttribute("src");
    if (!pdfSrc || !pdfSrc.includes("/latex-pdf?key=")) throw new Error("latest PDF was not loaded");
    results.latestPdf = true;

    await memberC.route("**/api/editor/update", (route) => route.fulfill({
      status: 500,
      contentType: "application/json",
      body: JSON.stringify({ ok: false, error: "e2e simulated failure" }),
    }));
    await memberC.evaluate(() => window.collab.view.dispatch({ changes: { from: window.collab.getText().length, insert: "FAIL_MARK" } }));
    await memberC.waitForFunction(() => document.querySelector("#saveStatus").textContent.includes("同步失败"), null, { timeout: 10000 });
    results.saveFailureVisible = true;

    await memberC.setViewportSize({ width: 390, height: 844 });
    await memberC.waitForFunction(() => document.querySelector("#paneResizer").getAttribute("aria-orientation") === "horizontal");
    const mobileEditorBefore = await memberC.locator(".editor-pane").boundingBox();
    const mobilePreviewBefore = await memberC.locator(".preview-pane").boundingBox();
    const mobileResizer = memberC.locator("#paneResizer");
    const mobileResizerBox = await mobileResizer.boundingBox();
    if (!mobileEditorBefore || !mobilePreviewBefore || !mobileResizerBox) throw new Error("mobile split panes are missing");
    await memberC.mouse.move(mobileResizerBox.x + mobileResizerBox.width / 2, mobileResizerBox.y + mobileResizerBox.height / 2);
    await memberC.mouse.down();
    await memberC.mouse.move(mobileResizerBox.x + mobileResizerBox.width / 2, mobileResizerBox.y + 65, { steps: 6 });
    await memberC.mouse.up();
    const mobileEditorAfter = await memberC.locator(".editor-pane").boundingBox();
    const mobilePreviewAfter = await memberC.locator(".preview-pane").boundingBox();
    const mobileMain = await memberC.locator(".editor-main").boundingBox();
    if (!mobileEditorAfter || !mobilePreviewAfter || !mobileMain
        || mobileEditorAfter.height <= mobileEditorBefore.height + 35
        || mobilePreviewAfter.height >= mobilePreviewBefore.height - 35
        || mobileEditorAfter.y < mobileMain.y
        || mobilePreviewAfter.y + mobilePreviewAfter.height > mobileMain.y + mobileMain.height + 1) {
      throw new Error("mobile split drag or pane bounds are invalid");
    }
    await memberC.screenshot({ path: path.join(ARTIFACT_DIR, "editor-mobile.png"), fullPage: true });
    results.resizableSplitMobile = true;

    const deleted = await admin.evaluate(async (name) => {
      const response = await fetch(`/delete?file=${encodeURIComponent(name)}`, { method: "POST" });
      return response.json();
    }, storedName);
    if (!deleted.ok) throw new Error(deleted.error || "cleanup failed");
    storedName = "";

    process.stdout.write(`${JSON.stringify(results, null, 2)}\n`);
  } finally {
    if (storedName) {
      try {
        await admin.evaluate(async (name) => fetch(`/delete?file=${encodeURIComponent(name)}`, { method: "POST" }), storedName);
      } catch (_) {}
    }
    await Promise.all(contexts.map((context) => context.close()));
    await browser.close();
  }
})().catch((error) => {
  console.error(error.stack || error);
  process.exit(1);
});
