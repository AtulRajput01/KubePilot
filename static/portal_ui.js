document.addEventListener("DOMContentLoaded", () => {
  const navBtns = document.querySelectorAll(".nav-btn");
  const tabContents = document.querySelectorAll(".tab-content");
  const pageTitle = document.getElementById("page-title");
  const pageSubtitle = document.getElementById("page-subtitle");
  const namespaceSelector = document.getElementById("namespace-selector");
  const activeNsBadge = document.getElementById("active-namespace-badge");
  const gatewayStatusLbl = document.getElementById("gateway-status-lbl");
  const llmStatusTag = document.getElementById("llm-status-tag");
  const writeModeBtn = document.getElementById("write-mode-btn");
  const llmConfigBtn = document.getElementById("llm-config-btn");

  const llmModal = document.getElementById("llm-modal");
  const llmProviderSelect = document.getElementById("llm-provider");
  const llmModelInput = document.getElementById("llm-model-input");
  const llmBaseUrlInput = document.getElementById("llm-base-url");
  const llmApiKeyInput = document.getElementById("llm-api-key");
  const llmSaveBtn = document.getElementById("llm-save-btn");
  const llmTestBtn = document.getElementById("llm-test-btn");
  const llmTestResult = document.getElementById("llm-test-result");
  const llmCancelBtn = document.getElementById("llm-cancel-btn");
  const llmClearBtn = document.getElementById("llm-clear-btn");

  const permModal = document.getElementById("permission-modal");
  const modalTitle = document.getElementById("modal-title");
  const modalDescription = document.getElementById("modal-description");
  const modalDetails = document.getElementById("modal-details");
  const modalConfirmBtn = document.getElementById("modal-confirm-btn");
  const modalCancelBtn = document.getElementById("modal-cancel-btn");

  const appContainer = document.getElementById("app-container");
  const authOverlay = document.getElementById("auth-overlay");
  const authForm = document.getElementById("auth-form");
  const authUsernameInput = document.getElementById("auth-username");
  const authPasswordInput = document.getElementById("auth-password");
  const authErrorBox = document.getElementById("auth-error");
  const authSubmitBtn = document.getElementById("auth-submit-btn");
  const authUserBox = document.getElementById("auth-user-box");
  const authUserLabel = document.getElementById("auth-user-label");
  const authLogoutBtn = document.getElementById("auth-logout-btn");
  const authTogglePwBtn = document.getElementById("auth-toggle-pw");
  let portalBooted = false;

  if (authTogglePwBtn && authPasswordInput) {
    authTogglePwBtn.addEventListener("click", () => {
      const showing = authPasswordInput.type === "text";
      authPasswordInput.type = showing ? "password" : "text";
      authTogglePwBtn.textContent = showing ? "👁" : "🙈";
      authTogglePwBtn.setAttribute("aria-label", showing ? "Show password" : "Hide password");
    });
  }

  const nativeFetch = window.fetch.bind(window);
  window.fetch = async (input, init) => {
    const res = await nativeFetch(input, init);
    const urlStr = typeof input === "string" ? input : (input?.url || "");
    if (res.status === 401 && urlStr.includes("/api/v1/") && !urlStr.includes("/api/v1/auth/")) {
      showLoginGate("Session expired. Please sign in again.");
    }
    return res;
  };

  function showLoginGate(errorMsg = "") {
    if (appContainer) appContainer.classList.add("auth-locked");
    if (authOverlay) authOverlay.style.display = "flex";
    if (authErrorBox) {
      if (errorMsg) {
        authErrorBox.textContent = errorMsg;
        authErrorBox.style.display = "block";
      } else {
        authErrorBox.textContent = "";
        authErrorBox.style.display = "none";
      }
    }
    if (authUsernameInput) authUsernameInput.focus();
  }

  function unlockPortal(status) {
    if (authOverlay) authOverlay.style.display = "none";
    if (appContainer) appContainer.classList.remove("auth-locked");
    if (authErrorBox) authErrorBox.style.display = "none";
    if (authUserBox) {
      if (status?.auth_enabled && status?.username) {
        authUserBox.style.display = "flex";
        if (authUserLabel) authUserLabel.textContent = `👤 ${status.username}`;
      } else {
        authUserBox.style.display = "none";
      }
    }
    if (!portalBooted) {
      portalBooted = true;
      updateWriteModeUI();
      initPersistentChatSessions();
      fetchGatewayStatus();
      fetchNamespaces();
      fetchClusterHealth();
      fetchLangfuseStats();
    }
  }

  async function checkAuthAndBoot() {
    try {
      const res = await nativeFetch("/api/v1/auth/status");
      const status = await res.json();
      if (status.authenticated) {
        unlockPortal(status);
      } else {
        const msg = status.misconfigured
          ? "Auth is enabled, but KUBEPILOT_AUTH_PASSWORD is not set in Secret/env."
          : "";
        showLoginGate(msg);
      }
    } catch (err) {
      showLoginGate("Unable to verify authentication status.");
    }
  }

  if (authForm) {
    authForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (authSubmitBtn) authSubmitBtn.disabled = true;
      if (authErrorBox) authErrorBox.style.display = "none";
      try {
        const res = await nativeFetch("/api/v1/auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            username: authUsernameInput?.value || "",
            password: authPasswordInput?.value || ""
          })
        });
        const data = await res.json();
        if (res.ok && data.authenticated) {
          if (authPasswordInput) authPasswordInput.value = "";
          portalBooted = false;
          unlockPortal(data);
        } else {
          showLoginGate(data.detail || "Invalid username or password.");
        }
      } catch (err) {
        showLoginGate("Connection failed while signing in.");
      } finally {
        if (authSubmitBtn) authSubmitBtn.disabled = false;
      }
    });
  }

  if (authLogoutBtn) {
    authLogoutBtn.addEventListener("click", async () => {
      await nativeFetch("/api/v1/auth/logout", { method: "POST" });
      portalBooted = false;
      if (authPasswordInput) authPasswordInput.value = "";
      showLoginGate("");
    });
  }

  let writeModeEnabled = false;
  let lastRbacSummary = null;
  let activeModalConfirmHandler = null;
  let activeModalCancelHandler = null;

  const SESSION_STORAGE_KEY = "kubepilot_active_session_id";
  function createSessionId() {
    return `chat-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
  }
  let activeSessionId = localStorage.getItem(SESSION_STORAGE_KEY) || createSessionId();
  localStorage.setItem(SESSION_STORAGE_KEY, activeSessionId);

  function getSelectedNamespace() {
    return namespaceSelector ? namespaceSelector.value : "all";
  }

  function getScopeText(ns) {
    return ns === "all" ? "all namespaces" : `namespace ${ns}`;
  }

  function updateWriteModeUI() {
    if (writeModeBtn) {
      if (writeModeEnabled) {
        writeModeBtn.className = "btn btn-write-on";
        writeModeBtn.textContent = "⚠️ Write Mode: ON";
      } else {
        writeModeBtn.className = "btn btn-write-off";
        writeModeBtn.textContent = "🔒 Enable Write Mode";
      }
    }
    if (gatewayStatusLbl) {
      if (!writeModeEnabled) {
        gatewayStatusLbl.textContent = "Gateway: Read-Only (Write Mode OFF)";
      } else {
        const rbacLabel = lastRbacSummary?.mode === "operator" ? "RBAC Allowed" : "RBAC Limited";
        gatewayStatusLbl.textContent = `Gateway: Write Mode ON (${rbacLabel})`;
      }
    }
  }

  function openPermissionModal({ title, description, detailsHtml, confirmLabel, onConfirm, onCancel }) {
    modalTitle.textContent = title;
    modalDescription.textContent = description;
    modalDetails.innerHTML = detailsHtml;
    modalConfirmBtn.textContent = confirmLabel || "Approve";
    activeModalConfirmHandler = onConfirm || null;
    activeModalCancelHandler = onCancel || null;
    permModal.classList.add("open");
  }

  function closePermissionModal() {
    permModal.classList.remove("open");
    activeModalConfirmHandler = null;
    activeModalCancelHandler = null;
  }

  modalConfirmBtn.addEventListener("click", async () => {
    const handler = activeModalConfirmHandler;
    closePermissionModal();
    if (handler) await handler();
  });

  modalCancelBtn.addEventListener("click", () => {
    const handler = activeModalCancelHandler;
    closePermissionModal();
    if (handler) handler();
  });

  permModal.addEventListener("click", (e) => {
    if (e.target === permModal) {
      const handler = activeModalCancelHandler;
      closePermissionModal();
      if (handler) handler();
    }
  });

  const LLM_PROVIDER_DEFAULTS = {
    openai: { model: "gpt-4o", baseUrl: "" },
    gemini: { model: "gemini-2.5-flash", baseUrl: "" },
    anthropic: { model: "claude-3-5-sonnet-latest", baseUrl: "" },
    deepseek: { model: "deepseek-chat", baseUrl: "" },
    openrouter: { model: "openai/gpt-4o", baseUrl: "https://openrouter.ai/api/v1/chat/completions" },
    ollama: { model: "llama3.1", baseUrl: "http://localhost:11434/v1/chat/completions" },
    custom: { model: "", baseUrl: "" }
  };

  if (llmProviderSelect) {
    llmProviderSelect.addEventListener("change", () => {
      const def = LLM_PROVIDER_DEFAULTS[llmProviderSelect.value];
      if (def) {
        llmModelInput.value = def.model;
        llmBaseUrlInput.value = def.baseUrl;
      }
    });
  }

  if (llmConfigBtn && llmModal) {
    llmConfigBtn.addEventListener("click", () => {
      const def = LLM_PROVIDER_DEFAULTS[llmProviderSelect.value];
      if (def && !llmModelInput.value) {
        llmModelInput.value = def.model;
      }
      llmModal.classList.add("open");
    });

    llmCancelBtn.addEventListener("click", () => llmModal.classList.remove("open"));
    llmModal.addEventListener("click", (e) => {
      if (e.target === llmModal) llmModal.classList.remove("open");
    });

    llmSaveBtn.addEventListener("click", async () => {
      const res = await fetch("/api/v1/llm/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          provider: llmProviderSelect.value,
          model: llmModelInput.value.trim(),
          base_url: llmBaseUrlInput.value.trim(),
          api_key: llmApiKeyInput.value.trim()
        })
      });
      const status = await res.json();
      llmApiKeyInput.value = "";
      llmModal.classList.remove("open");
      await fetchGatewayStatus();
      appendAssistantMessage(
        status.llm_connected
          ? `✅ Connected LLM provider **${status.provider}** (\`${status.model}\`).`
          : "⚠️ LLM saved, but no API key is set (still in Local Diagnostic Mode)."
      );
    });

    llmClearBtn.addEventListener("click", async () => {
      await fetch("/api/v1/llm/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ clear: true })
      });
      llmApiKeyInput.value = "";
      if (llmTestResult) llmTestResult.textContent = "";
      llmModal.classList.remove("open");
      await fetchGatewayStatus();
      appendAssistantMessage("ℹ️ Disconnected runtime LLM; switched back to Local Diagnostic Mode.");
    });

    if (llmTestBtn) {
      llmTestBtn.addEventListener("click", async () => {
        if (llmTestResult) llmTestResult.textContent = "Testing connection...";
        await fetch("/api/v1/llm/config", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            provider: llmProviderSelect.value,
            model: llmModelInput.value.trim(),
            base_url: llmBaseUrlInput.value.trim(),
            api_key: llmApiKeyInput.value.trim()
          })
        });
        const res = await fetch("/api/v1/llm/test", { method: "POST" });
        const data = await res.json();
        if (llmTestResult) {
          llmTestResult.textContent = data.ok
            ? `✅ Connected (${data.provider} / ${data.model}) in ${data.latency_ms}ms`
            : `❌ Failed: ${data.error}`;
        }
        await fetchGatewayStatus();
      });
    }
  }

  if (writeModeBtn) {
    writeModeBtn.addEventListener("click", async () => {
      if (writeModeEnabled) {
        writeModeEnabled = false;
        updateWriteModeUI();
        appendAssistantMessage("🔒 **Write Mode disabled.** KubePilot is back in strict **Read-Only** mode.");
        return;
      }

      await fetchGatewayStatus();
      const perms = lastRbacSummary?.permissions || {};
      const permLines = Object.entries(perms)
        .map(([k, v]) => `${k}: ${v.allowed ? "ALLOWED" : "DENIED"}`)
        .join("<br>");

      openPermissionModal({
        title: "Enable Write Mode?",
        description:
          "Grant permission to enable Write Mode. While enabled, KubePilot can propose Kubernetes write/scale/delete operations (subject to the ServiceAccount RBAC permissions attached to this pod) and will ask for confirmation before executing each operation.",
        detailsHtml: `<strong>Attached ServiceAccount RBAC Check:</strong><br>${permLines || "Checking RBAC permissions..."}`,
        confirmLabel: "Grant Write Mode",
        onConfirm: () => {
          writeModeEnabled = true;
          updateWriteModeUI();
          appendAssistantMessage("⚠️ **Write Mode enabled.** Every write, scale, or delete operation will still ask for your permission before executing.");
        }
      });
    });
  }

  function getTabMeta() {
    const scopeText = getScopeText(getSelectedNamespace());
    return {
      "tab-chat": {
        title: "KubePilot — Kubernetes AI Assistant",
        sub: "Plain-English Kubernetes troubleshooting & RBAC-aware operations powered by Parlant guidelines"
      },
      "tab-health": {
        title: "Cluster Workload & Pod Health Grid",
        sub: `Live status metrics for ${scopeText}`
      },
      "tab-context": {
        title: "Project Context Knowledge Base (SQLite)",
        sub: "Application README, service-to-service topology, and Ingress architecture loaded for AI reasoning"
      },
      "tab-langfuse": {
        title: "Langfuse AI Telemetry & Cost Tracking",
        sub: "Real-time prompt/completion tokens, latencies, and service cost telemetry"
      }
    };
  }

  navBtns.forEach(btn => {
    btn.addEventListener("click", () => {
      const tabId = btn.getAttribute("data-tab");

      navBtns.forEach(b => b.classList.remove("active"));
      tabContents.forEach(tc => tc.classList.remove("active"));

      btn.classList.add("active");
      document.getElementById(tabId).classList.add("active");

      const meta = getTabMeta()[tabId];
      if (meta) {
        pageTitle.textContent = meta.title;
        pageSubtitle.textContent = meta.sub;
      }

      if (tabId === "tab-health") fetchClusterHealth();
      if (tabId === "tab-context") fetchProjectContext();
      if (tabId === "tab-langfuse") fetchLangfuseStats();
      if (typeof syncLogAutoTail === "function") syncLogAutoTail();
    });
  });

  if (namespaceSelector) {
    namespaceSelector.addEventListener("change", () => {
      const ns = getSelectedNamespace();
      if (activeNsBadge) {
        activeNsBadge.textContent = ns === "all" ? "all namespaces" : ns;
      }
      const activeTab = document.querySelector(".nav-btn.active")?.getAttribute("data-tab");
      const meta = getTabMeta()[activeTab];
      if (meta) {
        pageSubtitle.textContent = meta.sub;
      }
      fetchGatewayStatus();
      fetchClusterHealth();
      if (activeTab === "tab-context") fetchProjectContext();
    });
  }

  const chatForm = document.getElementById("chat-form");
  const chatInput = document.getElementById("chat-input");
  const chatMessages = document.getElementById("chat-messages");
  const chatSessionsList = document.getElementById("chat-sessions-list");
  const newChatBtn = document.getElementById("new-chat-btn");
  const sessionContextBanner = document.getElementById("session-context-banner");
  const agentModelSelect = document.getElementById("agent-model");
  const sendBtn = document.getElementById("send-btn");
  const initialWelcomeHtml = chatMessages ? chatMessages.innerHTML : "";

  function updateSessionContextBanner(summary) {
    if (!sessionContextBanner) return;
    if (summary && summary.trim()) {
      sessionContextBanner.style.display = "block";
      sessionContextBanner.textContent = `🧠 Resumed Chat Context: ${summary}`;
    } else {
      sessionContextBanner.style.display = "none";
      sessionContextBanner.textContent = "";
    }
  }

  function renderSessionList(sessions) {
    if (!chatSessionsList) return;
    chatSessionsList.innerHTML = "";
    if (!sessions || sessions.length === 0) {
      const empty = document.createElement("span");
      empty.className = "text-muted";
      empty.style.fontSize = "0.76rem";
      empty.textContent = "No saved chats yet — start typing to auto-save (keeps last 3).";
      chatSessionsList.appendChild(empty);
      return;
    }

    sessions.forEach(s => {
      const pill = document.createElement("div");
      pill.className = `session-pill${s.session_id === activeSessionId ? " active" : ""}`;
      pill.title = s.context_summary || s.preview || s.title;
      const turnsCount = Math.max(1, Math.floor((s.message_count || 0) / 2));
      pill.innerHTML = `
        <span class="session-pill-title">${escapeHtml(s.title || s.session_id)}</span>
        <span class="session-pill-count">${turnsCount}t</span>
        <button type="button" class="session-delete-btn" title="Delete saved chat">&times;</button>
      `;
      pill.addEventListener("click", async (e) => {
        if (e.target.closest(".session-delete-btn")) return;
        await loadChatSession(s.session_id);
      });
      pill.querySelector(".session-delete-btn").addEventListener("click", async (e) => {
        e.stopPropagation();
        await fetch("/api/v1/chat/sessions/delete", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ session_id: s.session_id })
        });
        const remaining = await fetchChatSessions();
        if (s.session_id === activeSessionId) {
          if (remaining.length > 0) {
            await loadChatSession(remaining[0].session_id);
          } else {
            startFreshChat();
          }
        }
      });
      chatSessionsList.appendChild(pill);
    });
  }

  async function fetchChatSessions() {
    try {
      const res = await fetch("/api/v1/chat/sessions");
      if (!res.ok) return [];
      const data = await res.json();
      const sessions = data.sessions || [];
      renderSessionList(sessions);
      return sessions;
    } catch (err) {
      console.error("Error fetching chat sessions:", err);
      return [];
    }
  }

  function startFreshChat() {
    activeSessionId = createSessionId();
    localStorage.setItem(SESSION_STORAGE_KEY, activeSessionId);
    if (chatMessages && initialWelcomeHtml) {
      chatMessages.innerHTML = initialWelcomeHtml;
    }
    updateSessionContextBanner("");
    fetchChatSessions();
    if (chatInput) chatInput.focus();
  }

  async function loadChatSession(sessionId) {
    try {
      const res = await fetch(`/api/v1/chat/sessions?session_id=${encodeURIComponent(sessionId)}`);
      if (!res.ok) return false;
      const data = await res.json();
      activeSessionId = sessionId;
      localStorage.setItem(SESSION_STORAGE_KEY, activeSessionId);
      if (chatMessages) chatMessages.innerHTML = "";

      const msgs = data.ui_messages && data.ui_messages.length > 0
        ? data.ui_messages
        : (data.history || []).map(h => ({ role: h.role, content: h.content }));

      if (msgs.length === 0 && chatMessages && initialWelcomeHtml) {
        chatMessages.innerHTML = initialWelcomeHtml;
      } else {
        msgs.forEach((m, idx) => {
          const isLast = idx === msgs.length - 1;
          if (m.role === "user") {
            appendUserMessage(m.content, m.timestamp);
          } else {
            appendAssistantMessage(
              m.content,
              m.trace || null,
              isLast ? (data.pending_action || null) : null,
              m.thinking_steps || [],
              m.tools_called || [],
              m.timestamp
            );
          }
        });
      }
      updateSessionContextBanner(data.context_summary || "");
      await fetchChatSessions();
      return true;
    } catch (err) {
      console.error("Error loading chat session:", err);
      return false;
    }
  }

  async function initPersistentChatSessions() {
    const sessions = await fetchChatSessions();
    if (sessions.length === 0) return;
    const saved = sessions.find(s => s.session_id === activeSessionId);
    await loadChatSession(saved ? saved.session_id : sessions[0].session_id);
  }

  if (newChatBtn) {
    newChatBtn.addEventListener("click", startFreshChat);
  }

  chatForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const query = chatInput.value.trim();
    if (!query) return;

    chatInput.value = "";
    appendUserMessage(query);

    sendBtn.disabled = true;
    const streamBubble = createStreamingAssistantBubble();

    try {
      const selectedModel = agentModelSelect ? agentModelSelect.value.trim() : "";
      const selectedNamespace = getSelectedNamespace();
      const res = await fetch("/api/v1/chat/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          query: query,
          session_id: activeSessionId,
          model: selectedModel || null,
          namespace: selectedNamespace,
          write_mode: writeModeEnabled
        })
      });

      const contentType = res.headers.get("content-type") || "";
      if (!res.ok || !contentType.includes("text/event-stream") || !res.body) {
        const data = await res.json().catch(() => ({}));
        streamBubble.remove();
        if (res.ok && data.answer) {
          appendAssistantMessage(data.answer, data.trace, data.pending_action, data.thinking_steps, data.tools_called);
          updateSessionContextBanner(data.session_context || "");
          fetchChatSessions();
          fetchLangfuseStats();
        } else {
          appendAssistantMessage(`❌ **Error**: ${data.detail || "Failed to process query"}`);
        }
        return;
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let streamedMarkdown = "";
      let donePayload = null;
      let streamError = null;

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const frames = buffer.split("\n\n");
        buffer = frames.pop() || "";

        for (const frame of frames) {
          if (!frame.trim()) continue;
          let evType = "message";
          const dataLines = [];
          frame.split("\n").forEach(line => {
            if (line.startsWith("event:")) {
              evType = line.slice(6).trim();
            } else if (line.startsWith("data:")) {
              dataLines.push(line.slice(5).trim());
            }
          });
          if (dataLines.length === 0) continue;
          let payload = {};
          try {
            payload = JSON.parse(dataLines.join("\n"));
          } catch {
            continue;
          }

          if (evType === "status" && payload.message) {
            streamBubble.setStatus(payload.message);
          } else if (evType === "step" && payload.step) {
            streamBubble.addStep(payload.step);
          } else if (evType === "delta" && payload.text) {
            streamedMarkdown += payload.text;
            streamBubble.setAnswer(streamedMarkdown);
          } else if (evType === "done") {
            donePayload = payload;
          } else if (evType === "error") {
            streamError = payload.detail || "Streaming error";
          }
        }
      }

      streamBubble.remove();
      if (streamError) {
        appendAssistantMessage(`❌ **Error**: ${streamError}`);
      } else if (donePayload) {
        appendAssistantMessage(
          donePayload.answer,
          donePayload.trace,
          donePayload.pending_action,
          donePayload.thinking_steps,
          donePayload.tools_called
        );
        updateSessionContextBanner(donePayload.session_context || "");
        fetchChatSessions();
        fetchLangfuseStats();
        if (donePayload.action_executed && donePayload.action_executed.success) {
          fetchClusterHealth();
        }
      } else if (streamedMarkdown) {
        appendAssistantMessage(streamedMarkdown);
      }
    } catch (err) {
      streamBubble.remove();
      appendAssistantMessage("❌ **Connection Error**: Could not reach backend gateway.");
    } finally {
      sendBtn.disabled = false;
      chatInput.focus();
    }
  });

  document.querySelectorAll(".chip-btn").forEach(chip => {
    chip.addEventListener("click", () => {
      const q = chip.getAttribute("data-query");
      chatInput.value = q;
      chatForm.dispatchEvent(new Event("submit"));
    });
  });

  document.getElementById("refresh-data-btn").addEventListener("click", () => {
    fetchGatewayStatus();
    fetchNamespaces();
    fetchClusterHealth();
    fetchLangfuseStats();
  });

  function formatMessageTime(isoTs) {
    if (isoTs) {
      const d = new Date(isoTs);
      if (!Number.isNaN(d.getTime())) {
        return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      }
    }
    return new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  function appendUserMessage(text, isoTs) {
    const timeStr = formatMessageTime(isoTs);
    const wrapper = document.createElement("div");
    wrapper.className = "message-wrapper user";
    wrapper.innerHTML = `
      <div class="avatar">👤</div>
      <div class="message-body">
        <div class="message-header">
          <span class="author">DevOps Engineer</span>
          <span class="time">${timeStr}</span>
        </div>
        <div class="message-text">${escapeHtml(text)}</div>
      </div>
    `;
    chatMessages.appendChild(wrapper);
    chatMessages.scrollTop = chatMessages.scrollHeight;
  }

  async function executePendingAction(pendingAction, inlineCard) {
    if (!writeModeEnabled) {
      appendAssistantMessage("🔒 **Read-Only Mode Active**: Enable Write Mode in the top-right before executing write operations.");
      return;
    }
    try {
      const res = await fetch("/api/v1/k8s/execute", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          action_type: pendingAction.action_type,
          target: pendingAction.target,
          namespace: pendingAction.namespace,
          params: pendingAction.params || {},
          session_id: activeSessionId,
          write_mode: writeModeEnabled
        })
      });
      const execData = await res.json();
      if (inlineCard) inlineCard.remove();
      appendAssistantMessage(execData.answer || "Action completed.", execData.trace);
      updateSessionContextBanner(execData.session_context || "");
      fetchChatSessions();
      fetchClusterHealth();
      fetchLangfuseStats();
    } catch (err) {
      appendAssistantMessage("❌ **Execution Error**: Could not execute action.");
    }
  }

  function appendAssistantMessage(markdownText, traceData, pendingAction, thinkingSteps, toolsCalled, isoTs) {
    const timeStr = formatMessageTime(isoTs);
    const wrapper = document.createElement("div");
    wrapper.className = "message-wrapper assistant";

    const htmlContent = typeof marked !== "undefined" ? marked.parse(markdownText) : escapeHtml(markdownText);

    let thinkingHtml = "";
    const steps = Array.isArray(thinkingSteps) ? thinkingSteps : [];
    const tools = Array.isArray(toolsCalled) ? toolsCalled : [];
    if (steps.length > 0 || tools.length > 0) {
      const items = steps.map(s => `<li>${escapeHtml(s)}</li>`).join("");
      const toolLabel = tools.length > 0 ? ` (${tools.length} tool call${tools.length > 1 ? "s" : ""})` : "";
      thinkingHtml = `
        <details class="thinking-trace">
          <summary>🧠 Reasoning &amp; Tools${escapeHtml(toolLabel)}</summary>
          <ul>${items}</ul>
        </details>
      `;
    }

    let traceHtml = "";
    if (traceData) {
      const modelLabel = traceData.provider ? `${traceData.provider} / ${traceData.model}` : traceData.model;
      traceHtml = `
        <div class="trace-meta-tag">
          ⚡ Langfuse Trace: ${escapeHtml(traceData.trace_id)} | Model: ${escapeHtml(modelLabel)} | Tokens: ${traceData.total_tokens} (${traceData.prompt_tokens} in / ${traceData.completion_tokens} out) | Latency: ${traceData.latency_ms}ms | Cost: $${Number(traceData.cost_usd || 0).toFixed(4)}
        </div>
      `;
    }

    wrapper.innerHTML = `
      <div class="avatar"><img src="/static/kubepilot_avatar.svg" alt="" class="avatar-img" /></div>
      <div class="message-body">
        <div class="message-header">
          <span class="author">KubePilot Assistant</span>
          <span class="time">${timeStr}</span>
        </div>
        ${thinkingHtml}
        <div class="message-text">${htmlContent}</div>
        <div class="action-slot"></div>
        ${traceHtml}
      </div>
    `;

    if (pendingAction && pendingAction.rbac_allowed) {
      const slot = wrapper.querySelector(".action-slot");
      const card = document.createElement("div");
      card.className = "action-confirm-card";
      card.innerHTML = `
        <div class="action-confirm-meta">
          <strong>Pending Write Operation:</strong> <code>${escapeHtml(pendingAction.action_type)}</code> on <code>${escapeHtml(pendingAction.namespace)}/${escapeHtml(pendingAction.target)}</code>
        </div>
        <div class="action-confirm-buttons">
          <button type="button" class="btn btn-primary btn-sm approve-action-btn">Approve &amp; Execute</button>
          <button type="button" class="btn btn-secondary btn-sm cancel-action-btn">Cancel</button>
        </div>
      `;

      const approveBtn = card.querySelector(".approve-action-btn");
      const cancelBtn = card.querySelector(".cancel-action-btn");

      const promptActionPermission = () => {
        openPermissionModal({
          title: "Confirm Write Operation",
          description: "KubePilot is requesting permission to execute the following Kubernetes write operation:",
          detailsHtml: `
            <strong>Action:</strong> ${escapeHtml(pendingAction.action_type)}<br>
            <strong>Target:</strong> ${escapeHtml(pendingAction.namespace)}/${escapeHtml(pendingAction.target)}<br>
            <strong>Summary:</strong> ${escapeHtml(pendingAction.summary || "")}<br>
            <strong>RBAC Check:</strong> ALLOWED
          `,
          confirmLabel: "Approve & Execute",
          onConfirm: async () => {
            approveBtn.disabled = true;
            cancelBtn.disabled = true;
            await executePendingAction(pendingAction, card);
          },
          onCancel: () => {
            card.remove();
            appendAssistantMessage(`🛑 Cancelled \`${pendingAction.action_type}\` on \`${pendingAction.namespace}/${pendingAction.target}\`.`);
          }
        });
      };

      approveBtn.addEventListener("click", promptActionPermission);
      cancelBtn.addEventListener("click", () => {
        card.remove();
        appendAssistantMessage(`🛑 Cancelled \`${pendingAction.action_type}\` on \`${pendingAction.namespace}/${pendingAction.target}\`.`);
      });

      slot.appendChild(card);
      promptActionPermission();
    }

    chatMessages.appendChild(wrapper);
    chatMessages.scrollTop = chatMessages.scrollHeight;
  }

  function createStreamingAssistantBubble() {
    const wrapper = document.createElement("div");
    wrapper.className = "message-wrapper assistant";
    wrapper.innerHTML = `
      <div class="avatar"><img src="/static/kubepilot_avatar.svg" alt="" class="avatar-img" /></div>
      <div class="message-body">
        <div class="message-header">
          <span class="author">KubePilot Assistant</span>
          <span class="badge badge-info stream-status-badge">Reasoning...</span>
        </div>
        <details class="thinking-trace" open>
          <summary>🧠 Live Reasoning &amp; Tools</summary>
          <ul class="stream-steps-list"></ul>
        </details>
        <div class="message-text"><span class="pulse-dot"></span> Connecting to agent stream...</div>
      </div>
    `;
    const statusBadge = wrapper.querySelector(".stream-status-badge");
    const stepsList = wrapper.querySelector(".stream-steps-list");
    const textEl = wrapper.querySelector(".message-text");
    chatMessages.appendChild(wrapper);
    chatMessages.scrollTop = chatMessages.scrollHeight;

    return {
      setStatus(msg) {
        if (statusBadge) statusBadge.textContent = msg;
      },
      addStep(stepText) {
        if (stepsList) {
          const li = document.createElement("li");
          li.textContent = stepText;
          stepsList.appendChild(li);
          chatMessages.scrollTop = chatMessages.scrollHeight;
        }
      },
      setAnswer(mdText) {
        if (textEl) {
          textEl.innerHTML = typeof marked !== "undefined" ? marked.parse(mdText) : escapeHtml(mdText);
          chatMessages.scrollTop = chatMessages.scrollHeight;
        }
      },
      remove() {
        wrapper.remove();
      }
    };
  }

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function removeMessage(id) {
    const el = document.getElementById(id);
    if (el) el.remove();
  }

  async function fetchGatewayStatus() {
    try {
      const ns = getSelectedNamespace();
      const [healthRes, rbacRes] = await Promise.all([
        fetch(`/api/v1/health?namespace=${encodeURIComponent(ns)}`),
        fetch(`/api/v1/k8s/rbac?namespace=${encodeURIComponent(ns)}`)
      ]);
      if (rbacRes.ok) {
        lastRbacSummary = await rbacRes.json();
      }
      if (healthRes.ok) {
        const data = await healthRes.json();
        if (llmStatusTag && data.llm_status) {
          const llmLabel = data.llm_status.llm_connected
            ? `LLM: ${data.llm_status.provider} (${data.llm_status.model})`
            : "Local Diagnostic Engine (No LLM Key)";
          llmStatusTag.textContent = `KubePilot v1.3 • ${llmLabel}`;
        }
        if (llmConfigBtn && data.llm_status) {
          llmConfigBtn.textContent = data.llm_status.llm_connected
            ? `🟢 LLM: ${data.llm_status.provider}`
            : "⚙️ Configure LLM";
        }
        if (agentModelSelect && data.llm_status) {
          agentModelSelect.placeholder = data.llm_status.llm_connected
            ? `Auto (${data.llm_status.provider} / ${data.llm_status.model})`
            : "Auto (local-diagnostic-engine)";
        }
      }
      updateWriteModeUI();
    } catch (err) {
      console.error("Error fetching gateway status:", err);
    }
  }

  async function fetchNamespaces() {
    if (!namespaceSelector) return;
    try {
      const current = getSelectedNamespace();
      const res = await fetch("/api/v1/k8s/namespaces");
      if (!res.ok) return;
      const namespaces = await res.json();

      namespaceSelector.innerHTML = '<option value="all">All Namespaces</option>';
      namespaces.forEach(ns => {
        const opt = document.createElement("option");
        opt.value = ns;
        opt.textContent = ns;
        namespaceSelector.appendChild(opt);
      });

      if ([...namespaceSelector.options].some(o => o.value === current)) {
        namespaceSelector.value = current;
      }
      if (activeNsBadge) {
        const activeNs = getSelectedNamespace();
        activeNsBadge.textContent = activeNs === "all" ? "all namespaces" : activeNs;
      }
    } catch (err) {
      console.error("Error fetching namespaces:", err);
    }
  }

  async function fetchClusterHealth() {
    try {
      const ns = getSelectedNamespace();
      const qs = `?namespace=${encodeURIComponent(ns)}`;
      const res = await fetch(`/api/v1/k8s/summary${qs}`);
      if (!res.ok) return;
      const data = await res.json();

      const overallEl = document.getElementById("stat-overall");
      overallEl.textContent = data.health_status;
      overallEl.className = `stat-value ${data.health_status === "HEALTHY" ? "text-success" : (data.health_status === "DEGRADED" ? "text-warning" : "text-danger")}`;

      document.getElementById("stat-namespace").textContent = `Scope: ${getScopeText(data.namespace || ns)}`;
      document.getElementById("stat-total-pods").textContent = data.metrics.total_pods;
      document.getElementById("stat-unhealthy").textContent = data.unhealthy_pods.length;
      document.getElementById("stat-warnings").textContent = data.metrics.total_warning_events;

      const podsRes = await fetch(`/api/v1/k8s/pods${qs}`);
      if (!podsRes.ok) return;
      const pods = await podsRes.json();

      document.getElementById("pods-count-badge").textContent = `${pods.length} Pods`;
      const tbody = document.getElementById("pods-table-body");
      tbody.innerHTML = "";

      pods.forEach(p => {
        const tr = document.createElement("tr");
        const podName = escapeHtml(p.name);
        const podNs = escapeHtml(p.namespace || "default");
        const phase = escapeHtml(p.phase);
        const containers = p.containers || [];
        const containerSummary = containers.length > 1
          ? ` (${containers.map(c => c.name).join(", ")})`
          : "";
        const state = escapeHtml((containers[0]?.state || "N/A") + containerSummary);
        const nodeName = escapeHtml(p.node_name || "N/A");

        tr.innerHTML = `
          <td><strong>${podName}</strong></td>
          <td><code>${podNs}</code></td>
          <td><span class="badge ${p.phase === "Running" ? "badge-ns" : "badge-info"}">${phase}</span></td>
          <td><span class="${p.total_restarts > 0 ? "text-warning" : ""}">${p.total_restarts}</span></td>
          <td><code>${state}</code></td>
          <td>${nodeName}</td>
          <td>
            <button class="btn btn-secondary btn-sm view-logs-btn">View Logs</button>
          </td>
        `;
        tr.querySelector(".view-logs-btn").addEventListener("click", () => {
          window.fetchPodLogs(p.name, p.namespace, containers, false);
        });
        tbody.appendChild(tr);
      });
    } catch (err) {
      console.error("Error fetching cluster health:", err);
    }
  }

  const logContainerSelect = document.getElementById("log-container-select");
  const logPreviousCheck = document.getElementById("log-previous-check");
  const logAutoTailCheck = document.getElementById("log-auto-tail-check");
  const logRefreshBtn = document.getElementById("log-refresh-btn");
  let activeLogTarget = null;
  let logAutoTailTimer = null;

  function syncLogAutoTail() {
    if (logAutoTailTimer) {
      clearInterval(logAutoTailTimer);
      logAutoTailTimer = null;
    }
    const healthTabActive = document.getElementById("tab-health")?.classList.contains("active");
    if (logAutoTailCheck?.checked && activeLogTarget && healthTabActive) {
      logAutoTailTimer = setInterval(() => {
        if (activeLogTarget) {
          window.fetchPodLogs(
            activeLogTarget.podName,
            activeLogTarget.podNamespace,
            activeLogTarget.containers,
            true
          );
        }
      }, 3000);
    }
  }

  if (logContainerSelect) {
    logContainerSelect.addEventListener("change", () => {
      if (activeLogTarget) {
        window.fetchPodLogs(activeLogTarget.podName, activeLogTarget.podNamespace, activeLogTarget.containers, true);
      }
    });
  }
  if (logPreviousCheck) {
    logPreviousCheck.addEventListener("change", () => {
      if (activeLogTarget) {
        window.fetchPodLogs(activeLogTarget.podName, activeLogTarget.podNamespace, activeLogTarget.containers, true);
      }
    });
  }
  if (logAutoTailCheck) {
    logAutoTailCheck.addEventListener("change", syncLogAutoTail);
  }
  if (logRefreshBtn) {
    logRefreshBtn.addEventListener("click", () => {
      if (activeLogTarget) {
        window.fetchPodLogs(activeLogTarget.podName, activeLogTarget.podNamespace, activeLogTarget.containers, true);
      }
    });
  }

  window.fetchPodLogs = async function (podName, podNamespace, containers = [], preserveSelection = false) {
    const ns = podNamespace || getSelectedNamespace();
    activeLogTarget = { podName, podNamespace: ns, containers: Array.isArray(containers) ? containers : [] };
    if (logRefreshBtn) logRefreshBtn.disabled = false;

    if (logContainerSelect) {
      const prevSelected = preserveSelection ? logContainerSelect.value : "";
      logContainerSelect.innerHTML = "";
      if (activeLogTarget.containers.length > 0) {
        activeLogTarget.containers.forEach(c => {
          const opt = document.createElement("option");
          opt.value = c.name;
          opt.textContent = `${c.name} (${c.state || "running"})`;
          logContainerSelect.appendChild(opt);
        });
        if (prevSelected && [...logContainerSelect.options].some(o => o.value === prevSelected)) {
          logContainerSelect.value = prevSelected;
        }
        logContainerSelect.disabled = false;
      } else {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "Default container";
        logContainerSelect.appendChild(opt);
        logContainerSelect.disabled = true;
      }
    }

    const selectedContainer = logContainerSelect?.value || "";
    const previousMode = Boolean(logPreviousCheck?.checked);
    document.getElementById("active-log-pod").textContent =
      `Pod: ${ns}/${podName}` + (selectedContainer ? ` • Container: ${selectedContainer}` : "") + (previousMode ? " • previous" : "");

    const consoleEl = document.getElementById("log-console");
    if (!preserveSelection) {
      consoleEl.innerHTML = `<pre class="log-pre">Loading logs for ${escapeHtml(ns)}/${escapeHtml(podName)}...</pre>`;
    }

    try {
      const qs = new URLSearchParams({
        pod_name: podName,
        namespace: ns,
        previous: previousMode ? "true" : "false"
      });
      if (selectedContainer) qs.set("container", selectedContainer);

      const res = await fetch(`/api/v1/k8s/logs?${qs.toString()}`);
      const data = await res.json();
      let combined = data.logs || "";
      if (!previousMode && data.previous_logs && data.previous_logs.trim() && data.previous_logs.trim() !== combined.trim()) {
        combined += `\n\n--- Previous Crashed Container Logs ---\n${data.previous_logs}`;
      }
      consoleEl.innerHTML = `<pre class="log-pre">${escapeHtml(combined)}</pre>`;
      consoleEl.scrollTop = consoleEl.scrollHeight;
      syncLogAutoTail();
    } catch (err) {
      consoleEl.innerHTML = `<pre class="log-pre">Error loading logs for ${escapeHtml(podName)}</pre>`;
    }
  };

  async function fetchProjectContext() {
    try {
      const ns = encodeURIComponent(getSelectedNamespace());
      const res = await fetch(`/api/v1/context?namespace=${ns}`);
      if (!res.ok) return;
      const data = await res.json();
      renderProjectContext(data);
    } catch (err) {
      console.error("Error fetching project context:", err);
    }
  }

  function renderProjectContext(data) {
    const mode = data.mode || "live";
    const activeSource = data.active_source || "";
    const docs = data.docs || [];

    const titleEl = document.getElementById("ctx-project-title");
    if (titleEl) titleEl.textContent = data.project_title || "Live Cluster Auto-Discovery";

    const modeBadge = document.getElementById("ctx-mode-badge");
    if (modeBadge) {
      modeBadge.textContent = mode === "live"
        ? "🌐 Live Cluster Auto-Discovery (No custom doc selected)"
        : `📄 Selected Doc: ${activeSource}`;
      modeBadge.className = `badge ${mode === "live" ? "badge-info" : "badge-accent"}`;
    }

    const overviewEl = document.getElementById("ctx-overview-text");
    if (overviewEl) {
      overviewEl.textContent = data.overview_excerpt || (
        mode === "live"
          ? "Using live Kubernetes cluster discovery (namespaces, Ingresses, Services, Deployments)."
          : "Using selected project documentation."
      );
    }

    const selector = document.getElementById("ctx-active-selector");
    if (selector) {
      selector.innerHTML = '<option value="live">🌐 Live Cluster Auto-Discovery</option>';
      docs.forEach(d => {
        const opt = document.createElement("option");
        opt.value = d.source_path;
        opt.textContent = `📄 ${d.source_path} — ${d.title}`;
        selector.appendChild(opt);
      });
      selector.value = mode === "doc" && activeSource ? activeSource : "live";
    }

    const docsBody = document.getElementById("ctx-docs-body");
    if (docsBody) {
      docsBody.innerHTML = "";
      if (docs.length === 0) {
        const emptyTr = document.createElement("tr");
        emptyTr.innerHTML = `<td colspan="6" class="text-muted">No custom Markdown docs saved. Currently using <strong>Live Cluster Auto-Discovery</strong>. Upload or paste a README below if you want custom docs too.</td>`;
        docsBody.appendChild(emptyTr);
      } else {
        docs.forEach(d => {
          const isActive = mode === "doc" && activeSource === d.source_path;
          const tr = document.createElement("tr");
          tr.innerHTML = `
            <td><code>${escapeHtml(d.source_path)}</code> ${isActive ? '<span class="badge badge-accent">ACTIVE</span>' : ''}</td>
            <td>${escapeHtml(d.title)}</td>
            <td>${d.chunk_count}</td>
            <td>${d.edge_count}</td>
            <td>${escapeHtml(d.updated_at)}</td>
            <td style="display: flex; gap: 0.4rem;">
              <button type="button" class="btn ${isActive ? 'btn-primary' : 'btn-secondary'} btn-sm select-doc-btn">${isActive ? 'Selected' : 'Select'}</button>
              <button type="button" class="btn btn-secondary btn-sm delete-doc-btn">Delete</button>
            </td>
          `;
          tr.querySelector(".select-doc-btn").addEventListener("click", async () => {
            const selRes = await fetch("/api/v1/context/select", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ mode: "doc", source_path: d.source_path, namespace: getSelectedNamespace() })
            });
            if (selRes.ok) renderProjectContext(await selRes.json());
          });
          tr.querySelector(".delete-doc-btn").addEventListener("click", async () => {
            await fetch("/api/v1/context/delete", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ source_path: d.source_path })
            });
            await fetchProjectContext();
          });
          docsBody.appendChild(tr);
        });
      }
    }

    const edges = [...(data.ingress_routes || []).map(r => ({
      source_node: r.source_node,
      relation: "ingress_route",
      target_node: r.target_node,
      detail: r.detail
    })), ...(data.service_connections || [])];

    const badge = document.getElementById("ctx-edges-badge");
    if (badge) badge.textContent = `${edges.length} Links`;

    const topoBody = document.getElementById("ctx-topology-body");
    if (topoBody) {
      topoBody.innerHTML = "";
      if (edges.length === 0) {
        const emptyTopo = document.createElement("tr");
        emptyTopo.innerHTML = `<td colspan="4" class="text-muted">No Ingress routes or service topology links discovered in this scope yet.</td>`;
        topoBody.appendChild(emptyTopo);
      } else {
        edges.forEach(e => {
          const tr = document.createElement("tr");
          tr.innerHTML = `
            <td><code>${escapeHtml(e.source_node)}</code></td>
            <td><span class="badge badge-info">${escapeHtml(e.relation)}</span></td>
            <td><code>${escapeHtml(e.target_node)}</code></td>
            <td>${escapeHtml(e.detail || "")}</td>
          `;
          topoBody.appendChild(tr);
        });
      }
    }
  }

  const ctxSelector = document.getElementById("ctx-active-selector");
  if (ctxSelector) {
    ctxSelector.addEventListener("change", async () => {
      const val = ctxSelector.value;
      const payload = val === "live"
        ? { mode: "live", namespace: getSelectedNamespace() }
        : { mode: "doc", source_path: val, namespace: getSelectedNamespace() };
      const res = await fetch("/api/v1/context/select", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      if (res.ok) {
        renderProjectContext(await res.json());
      }
    });
  }

  const ctxDiscoverBtn = document.getElementById("ctx-discover-btn");
  if (ctxDiscoverBtn) {
    ctxDiscoverBtn.addEventListener("click", async () => {
      const statusEl = document.getElementById("ctx-save-status");
      if (statusEl) statusEl.textContent = "Discovering live cluster resources...";
      const res = await fetch("/api/v1/context/discover", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ namespace: getSelectedNamespace() })
      });
      if (res.ok) {
        renderProjectContext(await res.json());
        if (statusEl) statusEl.textContent = "Switched to Live Cluster Auto-Discovery.";
      }
    });
  }

  const ctxFileInput = document.getElementById("ctx-file-input");
  if (ctxFileInput) {
    ctxFileInput.addEventListener("change", async () => {
      const file = ctxFileInput.files?.[0];
      if (!file) return;
      const text = await file.text();
      const pathInput = document.getElementById("ctx-source-path");
      const mdInput = document.getElementById("ctx-markdown-input");
      const statusEl = document.getElementById("ctx-save-status");
      if (pathInput) pathInput.value = file.name;
      if (mdInput) mdInput.value = text;
      if (statusEl) statusEl.textContent = `Loaded '${file.name}' (${text.length} chars) — click Load & Activate Context.`;
    });
  }

  const ctxSyncBtn = document.getElementById("ctx-sync-btn");
  if (ctxSyncBtn) {
    ctxSyncBtn.addEventListener("click", async () => {
      const res = await fetch("/api/v1/context/sync", { method: "POST" });
      const syncData = await res.json();
      const statusEl = document.getElementById("ctx-save-status");
      if (statusEl) {
        statusEl.textContent = syncData.synced_count
          ? `Synced ${syncData.synced_count} configured doc(s).`
          : "No KUBEPILOT_CONTEXT_DOCS configured — staying on active context.";
      }
      await fetchProjectContext();
    });
  }

  const ctxClearBtn = document.getElementById("ctx-clear-btn");
  if (ctxClearBtn) {
    ctxClearBtn.addEventListener("click", async () => {
      await fetch("/api/v1/context/delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ clear_all: true })
      });
      const statusEl = document.getElementById("ctx-save-status");
      if (statusEl) statusEl.textContent = "Cleared saved docs — reverted to Live Cluster Auto-Discovery.";
      await fetchProjectContext();
    });
  }

  const ctxSaveBtn = document.getElementById("ctx-save-btn");
  if (ctxSaveBtn) {
    ctxSaveBtn.addEventListener("click", async () => {
      const sourcePath = (document.getElementById("ctx-source-path")?.value || "").trim();
      const markdown = (document.getElementById("ctx-markdown-input")?.value || "").trim();
      const replaceAll = Boolean(document.getElementById("ctx-replace-checkbox")?.checked);
      const statusEl = document.getElementById("ctx-save-status");

      if (!sourcePath && !markdown) {
        if (statusEl) statusEl.textContent = "Upload a .md file, enter a server path/URL, or paste markdown content.";
        return;
      }

      if (statusEl) statusEl.textContent = "Indexing context...";
      const res = await fetch("/api/v1/context/docs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          source_path: sourcePath || "custom-context.md",
          markdown: markdown || null,
          replace_all: replaceAll
        })
      });
      const result = await res.json();
      if (statusEl) {
        statusEl.textContent = res.ok
          ? `Saved (${result.status}, ${result.chunks || 0} sections, ${result.topology_edges || 0} links)`
          : `Error: ${result.detail || result.error}`;
      }
      if (res.ok) {
        await fetchProjectContext();
      }
    });
  }

  async function fetchLangfuseStats() {
    try {
      const res = await fetch("/api/v1/langfuse/stats");
      if (!res.ok) return;
      const data = await res.json();

      document.getElementById("lf-status").textContent = data.langfuse_status;
      document.getElementById("lf-total-cost").textContent = `$${data.metrics.total_cost_usd.toFixed(4)}`;
      document.getElementById("lf-prompt-tokens").textContent = data.metrics.total_prompt_tokens.toLocaleString();
      document.getElementById("lf-completion-tokens").textContent = data.metrics.total_completion_tokens.toLocaleString();

      const tbody = document.getElementById("traces-table-body");
      tbody.innerHTML = "";

      data.recent_traces.forEach(t => {
        const tr = document.createElement("tr");
        const modelDisplay = t.provider ? `${t.provider} / ${t.model}` : t.model;
        tr.innerHTML = `
          <td><code>${escapeHtml(t.trace_id)}</code></td>
          <td><span class="badge badge-accent">${escapeHtml(modelDisplay)}</span></td>
          <td>${escapeHtml(t.user_query)}</td>
          <td>${t.latency_ms} ms</td>
          <td>${t.prompt_tokens}</td>
          <td>${t.completion_tokens}</td>
          <td><strong>$${Number(t.cost_usd || 0).toFixed(4)}</strong></td>
        `;
        tbody.appendChild(tr);
      });
    } catch (err) {
      console.error("Error fetching Langfuse stats:", err);
    }
  }

  checkAuthAndBoot();
});
