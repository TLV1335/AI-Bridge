// Content Script chạy trong mỗi tab Gemini Web
// Không gọi fetch trực tiếp tới localhost; chỉ giao tiếp qua chrome.runtime với background.js

(function () {
  if (window.__GEMINI_BRIDGE_CONTENT_LOADED__) return;
  window.__GEMINI_BRIDGE_CONTENT_LOADED__ = true;

  console.log("[Gemini Bridge] Content script loaded on:", location.href);

  // Ưu tiên giao diện tiếng Việt trước, tiếng Anh dự phòng
  const SELECTORS = {
    input: [
      'rich-textarea div.ql-editor[contenteditable="true"]',
      'div.ql-editor[contenteditable="true"]',
      'div[role="textbox"][contenteditable="true"]'
    ],
    send: [
      'button[aria-label*="Gửi" i]',
      'button[mattooltip*="Gửi" i]',
      'button.send-button',
      'button[aria-label*="Send" i]',
      '.send-button-container button'
    ],
    stop: [
      'button[aria-label*="Dừng" i]',
      'button[aria-label*="Stop" i]',
      'mat-icon[data-mat-icon-name="stop"]',
      '.stop-icon',
      'button.stop-button'
    ]
  };

  const RETRY_SELECTORS = [
    'button[aria-label*="Thử lại" i]',
    'button[aria-label*="Tạo lại" i]',
    'button[aria-label*="Retry" i]',
    'button[aria-label*="Regenerate" i]',
    'button[mattooltip*="Thử lại" i]',
    'button[mattooltip*="Tạo lại" i]',
    'button[mattooltip*="Retry" i]',
    'button[mattooltip*="Regenerate" i]'
  ];

  const USER_QUERY_SELECTORS = [
    "user-query",
    ".query-text",
    '[data-test-id="user-query"]'
  ];

  function findWithMeta(key, requireVisible = false) {
    const list = SELECTORS[key] || [];
    for (let i = 0; i < list.length; i++) {
      const el = document.querySelector(list[i]);
      if (el && (!requireVisible || el.offsetParent !== null)) {
        return { el, index: i, selector: list[i] };
      }
    }
    return { el: null, index: -1, selector: null };
  }

  function isVisible(el) {
    if (!el) return false;
    if (el.offsetParent !== null) return true;
    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    return Boolean(rect && (rect.width > 0 || rect.height > 0));
  }

  function findRetryButton() {
    for (const selector of RETRY_SELECTORS) {
      const nodes = document.querySelectorAll(selector);
      for (let i = nodes.length - 1; i >= 0; i--) {
        const btn = nodes[i];
        if (!btn.disabled && btn.getAttribute("aria-disabled") !== "true" && isVisible(btn)) {
          return btn;
        }
      }
    }
    return null;
  }

  function isGenerating(fallbackLog) {
    const hit = findWithMeta("stop", true);
    if (hit.el) {
      if (hit.index > 0 && fallbackLog) {
        fallbackLog.add(`stop[${hit.index}]:${hit.selector}`);
      }
      return true;
    }
    return false;
  }

  // Sleep nhờ background.js để tránh Brave/Chromium throttle timer ở tab nền (active: false)
  async function bgSleep(ms) {
    const delay = Math.max(0, Number(ms) || 0);
    try {
      if (typeof chrome !== "undefined" && chrome.runtime && chrome.runtime.id) {
        await chrome.runtime.sendMessage({ type: "SLEEP", ms: delay });
        return;
      }
    } catch (_) {}
    await new Promise((resolve) => setTimeout(resolve, delay));
  }

  function getResponseNodes() {
    const modelResponses = document.querySelectorAll("model-response");
    if (modelResponses.length > 0) {
      return Array.from(modelResponses);
    }
    return Array.from(document.querySelectorAll("message-content, .model-response-text"));
  }

  function getRawResponseTexts() {
    return getResponseNodes()
      .map((node) => {
        const md = node.querySelector(".markdown, message-content") || node;
        return (md.innerText || md.textContent || "").trim();
      })
      .filter(Boolean);
  }

  function getLastUserMessageNode() {
    for (const selector of USER_QUERY_SELECTORS) {
      const nodes = document.querySelectorAll(selector);
      if (nodes.length > 0) {
        return nodes[nodes.length - 1];
      }
    }
    return null;
  }

  function getLastUserMessageText() {
    const node = getLastUserMessageNode();
    if (!node) return "";
    const textEl = node.querySelector(".query-text, .user-query-text") || node;
    return (textEl.innerText || textEl.textContent || "").trim();
  }

  function normalizePrefix(text, maxLen = 120) {
    return (text || "").replace(/\s+/g, " ").trim().slice(0, maxLen);
  }

  function hasResponseAfterLastUser() {
    const respNodes = getResponseNodes();
    if (respNodes.length === 0) return false;
    const lastResp = respNodes[respNodes.length - 1];
    const lastUser = getLastUserMessageNode();
    if (!lastUser) return true;
    if (lastUser === lastResp) return false;
    return Boolean(lastUser.compareDocumentPosition(lastResp) & Node.DOCUMENT_POSITION_FOLLOWING);
  }

  function getPageTextOutsideChat() {
    if (!document.body) return "";
    const clone = document.body.cloneNode(true);
    clone.querySelectorAll("model-response, user-query, .model-response-text").forEach((el) => el.remove());
    return (clone.innerText || clone.textContent || "").toLowerCase();
  }

  function getAlertTexts() {
    const nodes = document.querySelectorAll(
      '[role="alert"], [aria-live="assertive"], snack-bar, simple-snack-bar, mat-snack-bar-container, .error-message'
    );
    const parts = [];
    for (const el of nodes) {
      if (!isVisible(el)) continue;
      const txt = (el.innerText || el.textContent || "").trim();
      if (txt) parts.push(txt);
    }
    return parts;
  }

  function detectPageError() {
    const host = (location.hostname || "").toLowerCase();
    if (host.includes("accounts.google.com")) {
      return { type: "auth_expired", message: "Phiên đăng nhập Google đã hết hạn (accounts.google.com)." };
    }

    const captchaIframe = document.querySelector('iframe[src*="recaptcha"], iframe[src*="captcha"]');
    if (captchaIframe) {
      return { type: "captcha", message: "Phát hiện iframe CAPTCHA trên trang." };
    }

    const outsideChatText = getPageTextOutsideChat();
    const captchaTerms = ["verify you are human", "xác minh bạn không phải", "captcha"];
    if (captchaTerms.some((term) => outsideChatText.includes(term))) {
      return { type: "captcha", message: "Phát hiện yêu cầu xác minh CAPTCHA trên trang." };
    }

    const inputHit = findWithMeta("input");
    const sendHit = findWithMeta("send");
    const sendBlocked = !inputHit.el || !sendHit.el || sendHit.el.disabled || sendHit.el.getAttribute("aria-disabled") === "true";

    const alertTexts = getAlertTexts();
    const alertLower = alertTexts.join("\n").toLowerCase();

    const respNodes = getResponseNodes();
    const lastRespText = respNodes.length > 0
      ? (respNodes[respNodes.length - 1].innerText || respNodes[respNodes.length - 1].textContent || "").trim()
      : "";
    const lastRespLower = lastRespText.toLowerCase();

    // Kiểm tra yêu cầu đăng nhập chặn ô chat
    if (!inputHit.el) {
      const signInBtn = document.querySelector(
        'a[href*="accounts.google.com"], button[aria-label*="Đăng nhập" i], button[aria-label*="Sign in" i]'
      );
      const dialogs = Array.from(document.querySelectorAll('[role="dialog"], [aria-modal="true"]'));
      const loginDialog = dialogs.some((d) => {
        const txt = (d.innerText || d.textContent || "").toLowerCase();
        return txt.includes("sign in") || txt.includes("đăng nhập");
      });
      if (signInBtn || loginDialog || outsideChatText.includes("sign in to") || outsideChatText.includes("đăng nhập để")) {
        return { type: "auth_expired", message: "Không thấy ô chat và phát hiện màn hình yêu cầu đăng nhập." };
      }
    }

    // Kiểm tra rate limit
    const rateLimitTerms = [
      "too many requests",
      "quá nhiều yêu cầu",
      "reached your limit",
      "đạt đến giới hạn",
      "try again later"
    ];
    if (
      rateLimitTerms.some((term) => alertLower.includes(term)) ||
      (sendBlocked && rateLimitTerms.some((term) => outsideChatText.includes(term) || lastRespLower.includes(term)))
    ) {
      return { type: "rate_limit", message: "Gemini báo giới hạn tần suất / quá nhiều yêu cầu." };
    }

    // Kiểm tra lỗi chung của Gemini
    const geminiErrTerms = [
      "something went wrong",
      "đã xảy ra lỗi",
      "không thể tạo câu trả lời",
      "unable to process"
    ];
    if (geminiErrTerms.some((term) => alertLower.includes(term))) {
      return { type: "gemini_error", message: alertTexts[0] || "Gemini hiển thị thông báo lỗi." };
    }
    if (lastRespLower.length < 300 && geminiErrTerms.some((term) => lastRespLower.includes(term))) {
      return { type: "gemini_error", message: lastRespText || "Gemini trả về thông báo lỗi." };
    }

    return null;
  }

  function createPageError(type, message) {
    const err = new Error(message || type);
    err.errorType = type;
    err.hasRetryButton = Boolean(findRetryButton());
    return err;
  }

  function createMarkdownConverter() {
    if (typeof TurndownService === "undefined") return null;

    const td = new TurndownService({
      headingStyle: "atx",
      hr: "---",
      bulletListMarker: "-",
      codeBlockStyle: "fenced",
      fence: "```",
      emDelimiter: "*",
      strongDelimiter: "**"
    });

    if (typeof turndownPluginGfm !== "undefined" && turndownPluginGfm.gfm) {
      td.use(turndownPluginGfm.gfm);
    }

    // Tránh rò rỉ nhãn ngôn ngữ ở .code-block-decoration nếu thẻ cha không phải <code-block>
    td.addRule("ignoreCodeDecoration", {
      filter: function (node) {
        return Boolean(node && node.classList && node.classList.contains("code-block-decoration"));
      },
      replacement: function () {
        return "";
      }
    });

    // Xử lý code block của Gemini (<code-block>, .code-block, hoặc <pre> kèm .code-block-decoration)
    td.addRule("geminiCodeBlock", {
      filter: function (node) {
        if (!node || !node.tagName) return false;
        const tag = node.tagName.toLowerCase();
        if (tag === "code-block" || (tag === "div" && node.classList && node.classList.contains("code-block"))) {
          return Boolean(node.querySelector("pre"));
        }
        return tag === "pre";
      },
      replacement: function (_content, node) {
        const pre = node.tagName.toLowerCase() === "pre" ? node : node.querySelector("pre");
        if (!pre) return _content;

        let lang = "";
        const container = node.tagName.toLowerCase() === "pre"
          ? (node.closest("code-block, .code-block") || node.parentElement)
          : node;

        if (container) {
          const deco = container.querySelector(".code-block-decoration");
          if (deco) {
            const rawLang = (deco.textContent || "").trim();
            if (rawLang) {
              lang = rawLang.split(/\s+/)[0].toLowerCase().replace(/[^a-z0-9_+#.-]/g, "");
            }
          }
        }

        const codeEl = pre.querySelector("code") || pre;
        if (!lang && codeEl.className) {
          const match = codeEl.className.match(/(?:language|lang)-([a-z0-9_+#.-]+)/i);
          if (match) lang = match[1].toLowerCase();
        }
        if (!lang && pre.getAttribute("data-language")) {
          lang = pre.getAttribute("data-language").trim().toLowerCase();
        }

        const codeText = (codeEl.textContent || "").replace(/\r\n/g, "\n").replace(/\n+$/, "");
        return `\n\n\`\`\`${lang}\n${codeText}\n\`\`\`\n\n`;
      }
    });

    // Giữ nội dung ô bảng GFM trên 1 dòng hợp lệ
    td.addRule("gfmTableCellClean", {
      filter: ["th", "td"],
      replacement: function (content, node) {
        const cleaned = content
          .replace(/\r?\n+/g, " ")
          .replace(/\|/g, "\\|")
          .replace(/\s{2,}/g, " ")
          .trim();
        const cells = Array.from(node.parentNode ? node.parentNode.children : []);
        const idx = cells.indexOf(node);
        const prefix = idx === 0 ? "| " : " ";
        return `${prefix}${cleaned} |`;
      }
    });

    return td;
  }

  function stripTableWhitespaceNodes(root) {
    const tables = root.querySelectorAll("table, thead, tbody, tfoot, tr");
    for (const el of tables) {
      for (let child = el.firstChild; child;) {
        const next = child.nextSibling;
        if (child.nodeType === Node.COMMENT_NODE || (child.nodeType === Node.TEXT_NODE && !child.textContent.trim())) {
          el.removeChild(child);
        }
        child = next;
      }
    }
  }

  function extractLastResponseMarkdown() {
    const nodes = getResponseNodes();
    if (nodes.length === 0) return "";

    const lastNode = nodes[nodes.length - 1];
    const mdNode = lastNode.querySelector(".markdown, message-content") || lastNode;
    const clone = mdNode.cloneNode(true);

    // Xóa các phần tử UI thừa trước khi chuyển sang Markdown
    const uiJunkSelector = [
      ".code-block-decoration button",
      ".response-footer",
      "tts-control",
      "sources-carousel",
      "button",
      "mat-icon"
    ].join(", ");
    clone.querySelectorAll(uiJunkSelector).forEach((el) => el.remove());

    // KaTeX giữ nhiều bản biểu diễn của cùng một công thức trong DOM.
    clone.querySelectorAll(".katex").forEach((el) => {
      const source = el.querySelector('annotation[encoding="application/x-tex"]')?.textContent?.trim();
      const visual = el.querySelector(".katex-html")?.textContent;
      const math = el.querySelector(".katex-mathml math")?.textContent;
      if (source || visual || math) el.replaceWith(document.createTextNode(source || visual || math));
    });

    stripTableWhitespaceNodes(clone);

    const td = createMarkdownConverter();
    if (!td) {
      return (clone.innerText || clone.textContent || "").trim();
    }

    const markdown = td.turndown(clone)
      .replace(/\n{3,}/g, "\n\n")
      .trim();

    return markdown || (clone.innerText || clone.textContent || "").trim();
  }

  function fillQuillEditor(editor, text) {
    editor.focus();
    const lines = text.split("\n").map((line) => {
      const escaped = line.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
      return `<p>${escaped || "<br>"}</p>`;
    });
    editor.innerHTML = lines.join("");
    editor.classList.remove("ql-blank");

    const evOpts = { bubbles: true, cancelable: true, composed: true, inputType: "insertText", data: text };
    editor.dispatchEvent(new InputEvent("beforeinput", evOpts));
    editor.dispatchEvent(new InputEvent("input", evOpts));
    editor.dispatchEvent(new Event("change", { bubbles: true }));
    const rich = editor.closest("rich-textarea");
    if (rich) {
      rich.dispatchEvent(new InputEvent("input", evOpts));
      rich.dispatchEvent(new Event("change", { bubbles: true }));
    }
  }

  async function sendPromptAndWait(promptText, options = {}) {
    const isRetry = Boolean(options.isRetry);
    const afterReload = Boolean(options.afterReload);
    const startTimeoutMs = Number(options.startTimeoutMs) || 25000;
    const idleTimeoutMs = Number(options.idleTimeoutMs) || 25000;
    const hardCapMs = Number(options.hardCapMs) || 300000;

    const fallbackLog = new Set();

    let editorHit = { el: null, index: -1, selector: null };
    for (let i = 0; i < 30; i++) {
      const immediateErr = detectPageError();
      if (immediateErr && (immediateErr.type === "auth_expired" || immediateErr.type === "captcha" || immediateErr.type === "rate_limit")) {
        throw createPageError(immediateErr.type, immediateErr.message);
      }
      editorHit = findWithMeta("input");
      if (editorHit.el) break;
      await bgSleep(500);
    }

    const preErr = detectPageError();
    if (preErr && (preErr.type === "auth_expired" || preErr.type === "captcha" || preErr.type === "rate_limit")) {
      throw createPageError(preErr.type, preErr.message);
    }

    if (!editorHit.el) {
      throw createPageError("input_not_found", "Không tìm thấy ô nhập chat trên Gemini Web.");
    }
    if (editorHit.index > 0) {
      fallbackLog.add(`input[${editorHit.index}]:${editorHit.selector}`);
    }

    const beforeResponses = getRawResponseTexts();
    let prevCount = beforeResponses.length;
    let prevLastText = prevCount > 0 ? beforeResponses[prevCount - 1] : "";

    let skipTypingAndSend = false;
    let initialResponseStarted = false;

    // Chống gửi trùng khi retry: kiểm tra tin nhắn user cuối cùng trên DOM
    if (isRetry) {
      const promptPrefix = normalizePrefix(promptText, 120);
      const lastUserPrefix = normalizePrefix(getLastUserMessageText(), 120);

      if (promptPrefix && lastUserPrefix && lastUserPrefix === promptPrefix) {
        const answerAfterUser = hasResponseAfterLastUser();
        const currentlyGenerating = isGenerating(fallbackLog);
        const retryBtn = findRetryButton();

        // Nếu đã có câu trả lời mới hợp lệ (> 20 ký tự, không lỗi, không đang sinh) -> lấy luôn kết quả
        if (
          answerAfterUser &&
          !currentlyGenerating &&
          !preErr &&
          prevLastText.length > 20 &&
          (afterReload || !retryBtn)
        ) {
          const answer = extractLastResponseMarkdown() || prevLastText;
          return {
            answer,
            reusedExistingAnswer: true,
            selector_fallback_used: fallbackLog.size > 0 ? Array.from(fallbackLog).join(", ") : null
          };
        }

        // Nếu sau reload đã có câu trả lời > 20 ký tự và không lỗi (kể cả có nút Regenerate ở footer) -> lấy luôn
        if (afterReload && answerAfterUser && !currentlyGenerating && !preErr && prevLastText.length > 20) {
          const answer = extractLastResponseMarkdown() || prevLastText;
          return {
            answer,
            reusedExistingAnswer: true,
            selector_fallback_used: fallbackLog.size > 0 ? Array.from(fallbackLog).join(", ") : null
          };
        }

        if (currentlyGenerating) {
          skipTypingAndSend = true;
          initialResponseStarted = answerAfterUser && prevLastText.length > 0;
        } else if (retryBtn) {
          retryBtn.click();
          skipTypingAndSend = true;
          await bgSleep(400);
        }
      }
    }

    if (!skipTypingAndSend) {
      fillQuillEditor(editorHit.el, promptText);
      await bgSleep(400);

      const sendHit = findWithMeta("send");
      if (sendHit.el && sendHit.index > 0) {
        fallbackLog.add(`send[${sendHit.index}]:${sendHit.selector}`);
      }

      if (sendHit.el && !sendHit.el.disabled && sendHit.el.getAttribute("aria-disabled") !== "true") {
        sendHit.el.click();
      } else {
        const enterOpts = { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true, composed: true };
        editorHit.el.dispatchEvent(new KeyboardEvent("keydown", enterOpts));
        editorHit.el.dispatchEvent(new KeyboardEvent("keypress", enterOpts));
        editorHit.el.dispatchEvent(new KeyboardEvent("keyup", enterOpts));
        await bgSleep(300);
        const retryHit = findWithMeta("send");
        if (retryHit.el) {
          if (retryHit.index > 0) {
            fallbackLog.add(`send[${retryHit.index}]:${retryHit.selector}`);
          }
          retryHit.el.click();
        }
      }
    }

    const startTime = Date.now();
    let lastSeenText = initialResponseStarted ? prevLastText : "";
    let lastTextLength = lastSeenText.length;
    let lastProgressAt = Date.now();
    let stableCount = 0;
    let responseStarted = initialResponseStarted;

    while (Date.now() - startTime < hardCapMs) {
      await bgSleep(700);

      const pageErr = detectPageError();
      if (pageErr) {
        throw createPageError(pageErr.type, pageErr.message);
      }

      const currentResponses = getRawResponseTexts();
      const curCount = currentResponses.length;
      const curLastText = curCount > 0 ? currentResponses[curCount - 1] : "";
      const generating = isGenerating(fallbackLog);

      // Nếu Gemini tạm unmount node cũ khi bấm Retry
      if (curCount < prevCount) {
        prevCount = curCount;
        prevLastText = "";
      }

      if (curCount > prevCount || (curLastText && curLastText !== prevLastText)) {
        if (!responseStarted) {
          responseStarted = true;
          lastProgressAt = Date.now();
        }
      }

      // Start Timeout: quá startTimeoutMs mà không bắt đầu phản hồi mới và không có dấu hiệu đang sinh
      if (!responseStarted && !generating && Date.now() - startTime > startTimeoutMs) {
        throw createPageError(
          "no_response_started",
          `Không thấy Gemini bắt đầu phản hồi sau ${Math.round(startTimeoutMs / 1000)}s.`
        );
      }

      // Nếu nút Stop bật nhưng mãi không ra chữ quá startTimeoutMs + idleTimeoutMs
      if (!responseStarted && generating && Date.now() - startTime > startTimeoutMs + idleTimeoutMs) {
        throw createPageError(
          "stream_stalled",
          "Gemini kẹt ở trạng thái đang xử lý nhưng không xuất hiện nội dung."
        );
      }

      if (responseStarted && curLastText) {
        if (curLastText.length !== lastTextLength || curLastText !== lastSeenText) {
          lastProgressAt = Date.now();
          lastTextLength = curLastText.length;
        }

        if (!generating && curLastText === lastSeenText && curLastText.length > 0) {
          stableCount++;
          if (stableCount >= 3) {
            const finalErr = detectPageError();
            if (finalErr) {
              throw createPageError(finalErr.type, finalErr.message);
            }
            const answer = extractLastResponseMarkdown() || curLastText;
            return {
              answer,
              selector_fallback_used: fallbackLog.size > 0 ? Array.from(fallbackLog).join(", ") : null
            };
          }
        } else {
          stableCount = 0;
          lastSeenText = curLastText;

          if (Date.now() - lastProgressAt > idleTimeoutMs) {
            throw createPageError(
              "stream_stalled",
              `Phản hồi bị đứng im quá ${Math.round(idleTimeoutMs / 1000)}s.`
            );
          }
        }
      } else if (responseStarted && Date.now() - lastProgressAt > idleTimeoutMs) {
        throw createPageError(
          "stream_stalled",
          `Luồng phản hồi bị gián đoạn quá ${Math.round(idleTimeoutMs / 1000)}s.`
        );
      }
    }

    if (lastSeenText && !isGenerating(fallbackLog)) {
      const answer = extractLastResponseMarkdown() || lastSeenText;
      return {
        answer,
        selector_fallback_used: fallbackLog.size > 0 ? Array.from(fallbackLog).join(", ") : null
      };
    }

    throw createPageError(
      lastSeenText ? "stream_stalled" : "no_response_started",
      `Vượt giới hạn thời gian tối đa (${Math.round(hardCapMs / 1000)}s) khi chờ Gemini Web.`
    );
  }

  function runSelfTest() {
    const inputHit = findWithMeta("input");
    const sendHit = findWithMeta("send");
    const stopHit = findWithMeta("stop", true);
    const pageErr = detectPageError();
    const fallbacks = [];

    if (inputHit.index > 0) fallbacks.push(`input[${inputHit.index}]:${inputHit.selector}`);
    if (sendHit.index > 0) fallbacks.push(`send[${sendHit.index}]:${sendHit.selector}`);
    if (stopHit.index > 0) fallbacks.push(`stop[${stopHit.index}]:${stopHit.selector}`);

    return {
      ok: Boolean(inputHit.el) && !pageErr,
      input: {
        found: Boolean(inputHit.el),
        index: inputHit.index,
        selector: inputHit.selector
      },
      send: {
        found: Boolean(sendHit.el),
        index: sendHit.index,
        selector: sendHit.selector
      },
      stop: {
        found: Boolean(stopHit.el),
        index: stopHit.index,
        selector: stopHit.selector
      },
      hasRetryButton: Boolean(findRetryButton()),
      responseCount: getResponseNodes().length,
      pageError: pageErr,
      fallbacks,
      url: location.href,
      title: document.title
    };
  }

  // Chỉ lắng nghe lệnh từ background.js
  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (!msg) return false;

    if (msg.type === "ASK_GEMINI") {
      sendPromptAndWait(msg.prompt, {
        isRetry: Boolean(msg.isRetry),
        afterReload: Boolean(msg.afterReload),
        startTimeoutMs: msg.startTimeoutMs || 25000,
        idleTimeoutMs: msg.idleTimeoutMs || 25000,
        hardCapMs: msg.hardCapMs || msg.timeoutMs || 300000
      })
        .then((res) => sendResponse({
          ok: true,
          answer: res.answer,
          reusedExistingAnswer: Boolean(res.reusedExistingAnswer),
          selector_fallback_used: res.selector_fallback_used,
          url: location.href,
          title: document.title
        }))
        .catch((err) => sendResponse({
          ok: false,
          error: (err && err.message) || String(err),
          errorType: (err && err.errorType) || null,
          hasRetryButton: err && typeof err.hasRetryButton === "boolean"
            ? err.hasRetryButton
            : Boolean(findRetryButton()),
          url: location.href,
          title: document.title
        }));
      return true;
    }

    if (msg.type === "SELF_TEST") {
      try {
        sendResponse(runSelfTest());
      } catch (err) {
        sendResponse({
          ok: false,
          error: (err && err.message) || String(err),
          url: location.href,
          title: document.title
        });
      }
      return false;
    }

    if (msg.type === "CHECK_RETRY") {
      sendResponse({
        ok: true,
        hasRetryButton: Boolean(findRetryButton())
      });
      return false;
    }

    if (msg.type === "PING_TAB") {
      sendResponse({ ok: true, url: location.href, title: document.title });
      return false;
    }

    return false;
  });
})();
