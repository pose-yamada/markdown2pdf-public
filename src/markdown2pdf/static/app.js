(() => {
  "use strict";

  const tabConvert = document.getElementById("tab-convert");
  const tabLint = document.getElementById("tab-lint");
  const panelConvert = document.getElementById("panel-convert");
  const panelLint = document.getElementById("panel-lint");

  // --- PDF conversion elements ---
  const dropzone = document.getElementById("dropzone");
  const folderBtn = document.getElementById("folder-btn");
  const fileBtn = document.getElementById("file-btn");
  const folderInput = document.getElementById("folder-input");
  const fileInput = document.getElementById("file-input");

  const previewSection = document.getElementById("preview-section");
  const previewMode = document.getElementById("preview-mode");
  const previewMdList = document.getElementById("preview-md-list");
  const previewMdWarn = document.getElementById("preview-md-warn");
  const previewImgCount = document.getElementById("preview-img-count");
  const previewImgList = document.getElementById("preview-img-list");
  const convertBtn = document.getElementById("convert-btn");
  const clearBtn = document.getElementById("clear-btn");

  const loadingSection = document.getElementById("loading-section");
  const successSection = document.getElementById("success-section");
  const successFilename = document.getElementById("success-filename");
  const redownloadBtn = document.getElementById("redownload-btn");
  const downloadLintedMdBtn = document.getElementById("download-linted-md-btn");
  const convertLintSummary = document.getElementById("convert-lint-summary");
  const convertLintFixList = document.getElementById("convert-lint-fix-list");
  const errorSection = document.getElementById("error-section");
  const errorMessage = document.getElementById("error-message");
  const errorDetails = document.getElementById("error-details");

  // --- Lint-only form elements ---
  const lintDropzone = document.getElementById("lint-dropzone");
  const lintFileBtn = document.getElementById("lint-file-btn");
  const lintFileInput = document.getElementById("lint-file-input");
  const lintFileBar = document.getElementById("lint-file-bar");
  const lintSelectedName = document.getElementById("lint-selected-name");
  const lintRunBtn = document.getElementById("lint-run-btn");
  const lintClearBtn = document.getElementById("lint-clear-btn");
  const lintLoadingSection = document.getElementById("lint-loading-section");
  const lintSuccessSection = document.getElementById("lint-success-section");
  const lintStatusText = document.getElementById("lint-status-text");
  const lintDownloadBtn = document.getElementById("lint-download-btn");
  const lintCopyBtn = document.getElementById("lint-copy-btn");
  const lintFixList = document.getElementById("lint-fix-list");
  const lintOutputPreview = document.getElementById("lint-output-preview");
  const lintErrorSection = document.getElementById("lint-error-section");
  const lintErrorMessage = document.getElementById("lint-error-message");
  const lintErrorDetails = document.getElementById("lint-error-details");

  const OS_JUNK_NAMES = new Set([".DS_Store", "Thumbs.db"]);

  let pendingItems = [];
  let pendingSingleMdItem = null;
  let isZipMode = false;
  let lastBlobUrl = null;
  let lastDownloadName = "runbook.pdf";
  let lastConvertLintedUrl = null;
  let lastConvertLintedName = "runbook.md";

  let lintPendingFile = null;
  let lintBlobUrl = null;
  let lintDownloadName = "runbook.md";
  let lintFormattedText = "";

  function switchTab(mode) {
    const isConvert = mode === "convert";
    tabConvert.classList.toggle("active", isConvert);
    tabConvert.setAttribute("aria-selected", String(isConvert));
    panelConvert.classList.toggle("hidden", !isConvert);

    tabLint.classList.toggle("active", !isConvert);
    tabLint.setAttribute("aria-selected", String(!isConvert));
    panelLint.classList.toggle("hidden", isConvert);
  }

  tabConvert.addEventListener("click", () => switchTab("convert"));
  tabLint.addEventListener("click", () => switchTab("lint"));

  function revokeConvertUrls() {
    if (lastBlobUrl !== null) {
      URL.revokeObjectURL(lastBlobUrl);
      lastBlobUrl = null;
    }
    if (lastConvertLintedUrl !== null) {
      URL.revokeObjectURL(lastConvertLintedUrl);
      lastConvertLintedUrl = null;
    }
  }

  function revokeLintUrl() {
    if (lintBlobUrl !== null) {
      URL.revokeObjectURL(lintBlobUrl);
      lintBlobUrl = null;
    }
  }

  function triggerDownload(blobUrl, filename) {
    const anchor = document.createElement("a");
    anchor.href = blobUrl;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  }

  function renderFixItems(targetUl, fixes) {
    targetUl.innerHTML = "";
    if (!Array.isArray(fixes) || fixes.length === 0) {
      const li = document.createElement("li");
      li.textContent = "自動修正箇所はありませんでした（ルール準拠）。";
      targetUl.appendChild(li);
      return;
    }
    for (const fix of fixes) {
      const li = document.createElement("li");
      li.textContent = `${fix.description}: ${fix.count}件`;
      targetUl.appendChild(li);
    }
  }

  function extractErrorDetails(payload) {
    if (!payload) {
      return [];
    }
    if (Array.isArray(payload.details) && payload.details.length > 0) {
      return payload.details.map(String);
    }
    if (Array.isArray(payload.errors) && payload.errors.length > 0) {
      return payload.errors.map((err) => String(err.message || err));
    }
    return [];
  }

  // --- PDF conversion form handlers ---
  function hideResults() {
    successSection.classList.add("hidden");
    errorSection.classList.add("hidden");
    downloadLintedMdBtn.classList.add("hidden");
    convertLintSummary.classList.add("hidden");
    convertLintFixList.innerHTML = "";
    errorMessage.textContent = "";
    errorDetails.innerHTML = "";
  }

  function showError(message, details = []) {
    hideResults();
    errorMessage.textContent = message;
    for (const detail of details) {
      const li = document.createElement("li");
      li.textContent = detail;
      errorDetails.appendChild(li);
    }
    errorSection.classList.remove("hidden");
  }

  function showSuccess(filename, blobUrl) {
    hideResults();
    revokeConvertUrls();
    lastBlobUrl = blobUrl;
    lastDownloadName = filename;
    successFilename.textContent = filename;
    successSection.classList.remove("hidden");
  }

  function parseDownloadFilename(contentDisposition) {
    if (!contentDisposition) {
      return "runbook.pdf";
    }
    const utf8Match = contentDisposition.match(/filename\*=UTF-8''([^;\s]+)/i);
    if (utf8Match) {
      try {
        return decodeURIComponent(utf8Match[1]);
      } catch {
        // Fallback to quoted ASCII filename below
      }
    }
    const asciiMatch = contentDisposition.match(/filename="([^"]+)"/i);
    return asciiMatch ? asciiMatch[1] : "runbook.pdf";
  }

  function isOsJunk(relPath) {
    const parts = relPath.split("/").filter(Boolean);
    if (parts.length === 0) {
      return true;
    }
    return parts[0] === "__MACOSX" || OS_JUNK_NAMES.has(parts[parts.length - 1]);
  }

  function normalizePreviewPaths(items) {
    const splitItems = items.map((item) => ({
      item,
      parts: item.relPath.split("/").filter(Boolean),
    }));
    if (splitItems.length === 0) {
      return [];
    }
    const firstRoot = splitItems[0].parts[0];
    const shouldUnwrap =
      firstRoot !== "image" &&
      splitItems.every((entry) => entry.parts.length >= 2 && entry.parts[0] === firstRoot);

    return splitItems.map((entry) => ({
      item: entry.item,
      previewPath: (shouldUnwrap ? entry.parts.slice(1) : entry.parts).join("/"),
    }));
  }

  function renderPreview(items) {
    hideResults();
    const cleaned = items.filter((entry) => !isOsJunk(entry.relPath));
    pendingItems = cleaned;
    pendingSingleMdItem = null;

    if (cleaned.length === 0) {
      previewSection.classList.add("hidden");
      showError("有効なファイルが選択されていません。");
      return;
    }

    isZipMode = cleaned.length === 1 && cleaned[0].file.name.toLowerCase().endsWith(".zip");
    previewMdList.innerHTML = "";
    previewImgList.innerHTML = "";
    previewMdWarn.classList.add("hidden");
    previewMdWarn.textContent = "";

    if (isZipMode) {
      previewMode.textContent = "ZIP アーカイブ";
      const li = document.createElement("li");
      li.textContent = `${cleaned[0].file.name}（サーバー展開時に .md と image/ を検証）`;
      previewMdList.appendChild(li);

      previewImgCount.textContent = "-";
      const imgLi = document.createElement("li");
      imgLi.className = "empty-item";
      imgLi.textContent = "ZIP 内の image/ は変換時に検証されます";
      previewImgList.appendChild(imgLi);
    } else {
      previewMode.textContent = `フォルダ / 複数ファイル (${cleaned.length}件)`;
      const normalized = normalizePreviewPaths(cleaned);
      const mdEntries = [];
      const imageFiles = [];

      for (const entry of normalized) {
        const p = entry.previewPath;
        if (!p.includes("/") && p.toLowerCase().endsWith(".md") && !p.startsWith(".")) {
          mdEntries.push({ path: p, file: entry.item.file });
        } else if (p.startsWith("image/")) {
          imageFiles.push(p);
        }
      }

      if (mdEntries.length === 1) {
        pendingSingleMdItem = mdEntries[0];
      }

      if (mdEntries.length === 0) {
        const li = document.createElement("li");
        li.className = "empty-item";
        li.textContent = "見つかりません";
        previewMdList.appendChild(li);
        previewMdWarn.textContent = "直下に .md ファイルが 1 つ必要です。";
        previewMdWarn.classList.remove("hidden");
      } else {
        for (const entry of mdEntries.sort((a, b) => a.path.localeCompare(b.path))) {
          const li = document.createElement("li");
          li.textContent = entry.path;
          previewMdList.appendChild(li);
        }
        if (mdEntries.length > 1) {
          previewMdWarn.textContent = `直下に .md ファイルが ${mdEntries.length} 件あります（1 件のみにしてください）。`;
          previewMdWarn.classList.remove("hidden");
        }
      }

      previewImgCount.textContent = String(imageFiles.length);
      if (imageFiles.length === 0) {
        const li = document.createElement("li");
        li.className = "empty-item";
        li.textContent = "画像なし";
        previewImgList.appendChild(li);
      } else {
        for (const name of imageFiles.sort()) {
          const li = document.createElement("li");
          li.textContent = name;
          previewImgList.appendChild(li);
        }
      }
    }

    previewSection.classList.remove("hidden");
  }

  function fromFileList(fileList) {
    const items = [];
    for (const file of Array.from(fileList)) {
      const relPath =
        file.webkitRelativePath && file.webkitRelativePath.length > 0
          ? file.webkitRelativePath
          : file.name;
      items.push({ file, relPath });
    }
    return items;
  }

  function readAllDirectoryEntries(reader) {
    return new Promise((resolve, reject) => {
      const allEntries = [];
      function readBatch() {
        reader.readEntries((batch) => {
          if (batch.length === 0) {
            resolve(allEntries);
          } else {
            allEntries.push(...batch);
            readBatch();
          }
        }, reject);
      }
      readBatch();
    });
  }

  function entryToFile(fileEntry) {
    return new Promise((resolve, reject) => {
      fileEntry.file(resolve, reject);
    });
  }

  async function collectEntryItems(entry) {
    if (entry.isFile) {
      const file = await entryToFile(entry);
      const relPath = entry.fullPath ? entry.fullPath.replace(/^\/+/, "") : file.name;
      return [{ file, relPath }];
    }
    if (entry.isDirectory) {
      const reader = entry.createReader();
      const children = await readAllDirectoryEntries(reader);
      const collected = [];
      for (const child of children) {
        const subItems = await collectEntryItems(child);
        collected.push(...subItems);
      }
      return collected;
    }
    return [];
  }

  async function extractDroppedItems(dataTransfer) {
    const dtItems = dataTransfer.items;
    if (dtItems && dtItems.length > 0 && typeof dtItems[0].webkitGetAsEntry === "function") {
      const entries = [];
      for (const dtItem of Array.from(dtItems)) {
        const entry = dtItem.webkitGetAsEntry();
        if (entry !== null) {
          entries.push(entry);
        }
      }
      if (entries.length > 0) {
        const results = [];
        for (const entry of entries) {
          const collected = await collectEntryItems(entry);
          results.push(...collected);
        }
        return results;
      }
    }
    return fromFileList(dataTransfer.files);
  }

  async function fetchLintedMdForConversion(mdEntry) {
    try {
      const lintForm = new FormData();
      lintForm.append("file", mdEntry.file, mdEntry.file.name);
      const lintResp = await fetch("/api/lint", { method: "POST", body: lintForm });
      if (!lintResp.ok) {
        return;
      }
      const payload = await lintResp.json();
      if (!payload || !payload.valid || typeof payload.formatted_markdown !== "string") {
        return;
      }
      const mdBlob = new Blob([payload.formatted_markdown], { type: "text/markdown;charset=utf-8" });
      if (lastConvertLintedUrl !== null) {
        URL.revokeObjectURL(lastConvertLintedUrl);
      }
      lastConvertLintedUrl = URL.createObjectURL(mdBlob);
      lastConvertLintedName = payload.filename || mdEntry.file.name;
      downloadLintedMdBtn.classList.remove("hidden");
      if (Array.isArray(payload.fixes) && payload.fixes.length > 0) {
        renderFixItems(convertLintFixList, payload.fixes);
        convertLintSummary.classList.remove("hidden");
      }
    } catch {
      // Optional lint download button stays hidden if auxiliary lint request fails
    }
  }

  async function submitConversion() {
    if (pendingItems.length === 0) {
      return;
    }

    hideResults();
    convertBtn.disabled = true;
    clearBtn.disabled = true;
    loadingSection.classList.remove("hidden");

    try {
      const formData = new FormData();
      if (isZipMode) {
        formData.append("archive", pendingItems[0].file, pendingItems[0].file.name);
      } else {
        for (const item of pendingItems) {
          formData.append("files", item.file, item.file.name);
          formData.append("paths", item.relPath);
        }
      }

      const response = await fetch("/api/convert", {
        method: "POST",
        body: formData,
      });

      if (!response.ok) {
        let message = `変換に失敗しました (HTTP ${response.status})`;
        let details = [];
        try {
          const payload = await response.json();
          if (payload && typeof payload.error === "string") {
            message = payload.error;
          }
          details = extractErrorDetails(payload);
        } catch {
          // Keep fallback HTTP error message
        }
        showError(message, details);
        return;
      }

      const pdfBlob = await response.blob();
      const filename = parseDownloadFilename(response.headers.get("Content-Disposition"));
      const blobUrl = URL.createObjectURL(pdfBlob);
      showSuccess(filename, blobUrl);
      triggerDownload(blobUrl, filename);

      if (!isZipMode && pendingSingleMdItem !== null) {
        await fetchLintedMdForConversion(pendingSingleMdItem);
      }
    } catch {
      showError("サーバーとの通信に失敗しました。サーバーが稼働しているか確認してください。");
    } finally {
      loadingSection.classList.add("hidden");
      convertBtn.disabled = false;
      clearBtn.disabled = false;
    }
  }

  folderBtn.addEventListener("click", () => folderInput.click());
  fileBtn.addEventListener("click", () => fileInput.click());

  folderInput.addEventListener("change", () => {
    if (folderInput.files && folderInput.files.length > 0) {
      renderPreview(fromFileList(folderInput.files));
      folderInput.value = "";
    }
  });

  fileInput.addEventListener("change", () => {
    if (fileInput.files && fileInput.files.length > 0) {
      renderPreview(fromFileList(fileInput.files));
      fileInput.value = "";
    }
  });

  dropzone.addEventListener("dragenter", (event) => {
    event.preventDefault();
    event.stopPropagation();
    dropzone.classList.add("drag-over");
  });

  dropzone.addEventListener("dragover", (event) => {
    event.preventDefault();
    event.stopPropagation();
    dropzone.classList.add("drag-over");
  });

  dropzone.addEventListener("dragleave", (event) => {
    event.preventDefault();
    event.stopPropagation();
    if (!dropzone.contains(event.relatedTarget)) {
      dropzone.classList.remove("drag-over");
    }
  });

  dropzone.addEventListener("drop", async (event) => {
    event.preventDefault();
    event.stopPropagation();
    dropzone.classList.remove("drag-over");
    try {
      const items = await extractDroppedItems(event.dataTransfer);
      renderPreview(items);
    } catch {
      showError("ドロップされたファイルの読み込みに失敗しました。");
    }
  });

  convertBtn.addEventListener("click", submitConversion);

  clearBtn.addEventListener("click", () => {
    pendingItems = [];
    pendingSingleMdItem = null;
    isZipMode = false;
    previewSection.classList.add("hidden");
    hideResults();
    revokeConvertUrls();
  });

  redownloadBtn.addEventListener("click", () => {
    if (lastBlobUrl !== null) {
      triggerDownload(lastBlobUrl, lastDownloadName);
    }
  });

  downloadLintedMdBtn.addEventListener("click", () => {
    if (lastConvertLintedUrl !== null) {
      triggerDownload(lastConvertLintedUrl, lastConvertLintedName);
    }
  });

  // --- Markdown lint-only form handlers ---
  function hideLintResults() {
    lintSuccessSection.classList.add("hidden");
    lintErrorSection.classList.add("hidden");
    lintErrorMessage.textContent = "";
    lintErrorDetails.innerHTML = "";
    lintFixList.innerHTML = "";
    lintOutputPreview.value = "";
    lintCopyBtn.textContent = "クリップボードにコピー";
  }

  function showLintError(message, details = []) {
    hideLintResults();
    revokeLintUrl();
    lintFormattedText = "";
    lintErrorMessage.textContent = message;
    for (const detail of details) {
      const li = document.createElement("li");
      li.textContent = detail;
      lintErrorDetails.appendChild(li);
    }
    lintErrorSection.classList.remove("hidden");
  }

  function showLintSuccess(payload) {
    hideLintResults();
    revokeLintUrl();
    lintDownloadName = payload.filename || "runbook.md";
    lintFormattedText = payload.formatted_markdown || "";
    const blob = new Blob([lintFormattedText], { type: "text/markdown;charset=utf-8" });
    lintBlobUrl = URL.createObjectURL(blob);

    const fixCount = Array.isArray(payload.fixes)
      ? payload.fixes.reduce((sum, item) => sum + (Number(item.count) || 0), 0)
      : 0;
    lintStatusText.textContent =
      fixCount > 0
        ? `${lintDownloadName} — ${fixCount}箇所を自動修正しました。`
        : `${lintDownloadName} — 問題は見つかりませんでした。`;

    renderFixItems(lintFixList, payload.fixes || []);
    lintOutputPreview.value = lintFormattedText;
    lintSuccessSection.classList.remove("hidden");
  }

  function setLintFile(file) {
    hideLintResults();
    if (!file) {
      return;
    }
    if (!file.name.toLowerCase().endsWith(".md") && !file.name.toLowerCase().endsWith(".markdown")) {
      lintPendingFile = null;
      lintFileBar.classList.add("hidden");
      showLintError("リント対象には .md ファイルを選択してください。");
      return;
    }
    lintPendingFile = file;
    lintSelectedName.textContent = file.name;
    lintFileBar.classList.remove("hidden");
  }

  async function submitLint() {
    if (lintPendingFile === null) {
      return;
    }
    hideLintResults();
    lintRunBtn.disabled = true;
    lintClearBtn.disabled = true;
    lintLoadingSection.classList.remove("hidden");

    try {
      const formData = new FormData();
      formData.append("file", lintPendingFile, lintPendingFile.name);
      const response = await fetch("/api/lint", {
        method: "POST",
        body: formData,
      });

      let payload = null;
      try {
        payload = await response.json();
      } catch {
        payload = null;
      }

      if (!response.ok || !payload || !payload.valid) {
        const msg =
          payload && typeof payload.error === "string"
            ? payload.error
            : `リントに失敗しました (HTTP ${response.status})`;
        showLintError(msg, extractErrorDetails(payload));
        return;
      }

      showLintSuccess(payload);
    } catch {
      showLintError("サーバーとの通信に失敗しました。サーバーが稼働しているか確認してください。");
    } finally {
      lintLoadingSection.classList.add("hidden");
      lintRunBtn.disabled = false;
      lintClearBtn.disabled = false;
    }
  }

  lintFileBtn.addEventListener("click", () => lintFileInput.click());

  lintFileInput.addEventListener("change", () => {
    if (lintFileInput.files && lintFileInput.files.length > 0) {
      setLintFile(lintFileInput.files[0]);
      lintFileInput.value = "";
    }
  });

  lintDropzone.addEventListener("dragenter", (event) => {
    event.preventDefault();
    event.stopPropagation();
    lintDropzone.classList.add("drag-over");
  });

  lintDropzone.addEventListener("dragover", (event) => {
    event.preventDefault();
    event.stopPropagation();
    lintDropzone.classList.add("drag-over");
  });

  lintDropzone.addEventListener("dragleave", (event) => {
    event.preventDefault();
    event.stopPropagation();
    if (!lintDropzone.contains(event.relatedTarget)) {
      lintDropzone.classList.remove("drag-over");
    }
  });

  lintDropzone.addEventListener("drop", async (event) => {
    event.preventDefault();
    event.stopPropagation();
    lintDropzone.classList.remove("drag-over");
    try {
      const items = await extractDroppedItems(event.dataTransfer);
      const mdItems = items.filter((entry) => !isOsJunk(entry.relPath));
      if (mdItems.length !== 1) {
        lintPendingFile = null;
        lintFileBar.classList.add("hidden");
        showLintError("リント専用フォームには単一の .md ファイルを 1 つだけドロップしてください。");
        return;
      }
      setLintFile(mdItems[0].file);
      await submitLint();
    } catch {
      showLintError("ドロップされたファイルの読み込みに失敗しました。");
    }
  });

  lintRunBtn.addEventListener("click", submitLint);

  lintClearBtn.addEventListener("click", () => {
    lintPendingFile = null;
    lintFileBar.classList.add("hidden");
    hideLintResults();
    revokeLintUrl();
    lintFormattedText = "";
  });

  lintDownloadBtn.addEventListener("click", () => {
    if (lintBlobUrl !== null) {
      triggerDownload(lintBlobUrl, lintDownloadName);
    }
  });

  lintCopyBtn.addEventListener("click", async () => {
    if (!lintFormattedText) {
      return;
    }
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(lintFormattedText);
      } else {
        lintOutputPreview.focus();
        lintOutputPreview.select();
        document.execCommand("copy");
      }
      lintCopyBtn.textContent = "コピーしました";
      setTimeout(() => {
        lintCopyBtn.textContent = "クリップボードにコピー";
      }, 2000);
    } catch {
      showLintError("クリップボードへのコピーに失敗しました。プレビュー欄から手動でコピーしてください。");
    }
  });
})();
