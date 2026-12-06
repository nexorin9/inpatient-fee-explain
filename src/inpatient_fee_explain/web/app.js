/* ============================================================================
 * 住院费用解释系统 · 主屏前端（接真实业务）
 * ----------------------------------------------------------------------------
 * 主路径：输入住院号 → POST /api/v1/attribution → 订阅 SSE 看五步进度 →
 *         终态后 GET /evidence 渲染队列与依据卡 → 勾选 → select / authorize /
 *         submit 三次调用推进 HIS 退费流程。
 *
 * 三条界面规矩：
 *   · 只渲染后端给的事实：行号出处、判定、依据原文都来自接口，前端不自己判；
 *   · 未经勾选与组长授权的条目不出现在提交载荷里（载荷只由勾选框构造）；
 *   · 出错就把错误码与处置提示原样显示，不吞、不改写成「系统繁忙」。
 * ========================================================================== */

(function () {
  "use strict";

  var API = "/api/v1";
  var body = document.body;

  var state = {
    sessionId: "",
    admissionNo: "",
    queue: [],
    cards: [],
    overallRules: [],
    selectedFeeLineId: "",
    source: null,
    lastEventId: 0,
    steps: [],
    sourceDetails: {},
    notice: {},
    attributionState: ""
  };

  /* ---------- 小工具 ---------------------------------------------------- */

  function byId(id) {
    return document.getElementById(id);
  }

  function slot(root, name) {
    return root.querySelector('[data-slot="' + name + '"]');
  }

  function setText(node, text) {
    if (node) {
      node.textContent = text === null || text === undefined || text === "" ? "—" : String(text);
    }
  }

  function cloneTemplate(id) {
    var tpl = byId(id);
    return tpl ? tpl.content.firstElementChild.cloneNode(true) : null;
  }

  function money(text) {
    if (text === null || text === undefined || text === "") {
      return "—";
    }
    var value = Number(text);
    if (isNaN(value)) {
      return String(text);
    }
    return "¥" + value.toFixed(2);
  }

  function shortTime(iso) {
    if (!iso) {
      return "—";
    }
    var match = String(iso).match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/);
    if (!match) {
      return String(iso);
    }
    return match[2] + "-" + match[3] + " " + match[4] + ":" + match[5];
  }

  function fullTime(iso) {
    if (!iso) {
      return "—";
    }
    var match = String(iso).match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/);
    if (!match) {
      return String(iso);
    }
    return match[1] + "-" + match[2] + "-" + match[3] + " " + match[4] + ":" + match[5];
  }

  function badgeClass(kind) {
    if (kind === "success" || kind === "warning" || kind === "danger" || kind === "info") {
      return "badge badge--" + kind;
    }
    return "badge badge--muted";
  }

  /* ---------- Toast ----------------------------------------------------- */

  var toast = byId("toast");
  var toastText = byId("toast-text");
  var toastTimer = null;
  var selectionBar = document.querySelector(".selection");

  /* toast 不许盖住底部勾选区：把勾选区实测高度写进 --layout-toast-lift。
     勾选区高度随反馈条、待办队列与折行变化，所以每次显示与窗口变化都重算。 */
  function syncToastLift() {
    if (!selectionBar) {
      return;
    }
    var height = Math.round(selectionBar.getBoundingClientRect().height);
    document.documentElement.style.setProperty("--layout-toast-lift", height + "px");
  }

  function showToast(message, isError) {
    if (!toast || !toastText) {
      return;
    }
    syncToastLift();
    toastText.textContent = message;
    toast.classList.toggle("is-error", Boolean(isError));
    toast.classList.toggle("is-success", !isError);
    toast.hidden = false;
    if (toastTimer) {
      window.clearTimeout(toastTimer);
    }
    toastTimer = window.setTimeout(function () {
      toast.hidden = true;
    }, isError ? 8000 : 4000);
  }

  /* ---------- 视图切换 --------------------------------------------------- */

  var viewButtons = Array.prototype.slice.call(document.querySelectorAll("[data-view-btn]"));

  /* 空态三档：idle（未查询）/ no-fees（取到住院但没有费用行）/ all-bound（全部绑定成功） */
  function setEmptyVariant(kind) {
    body.setAttribute("data-empty", kind || "idle");
  }

  /* 错态两档：datasource（数据源不可用）/ basis（依据不完整） */
  function setErrorVariant(kind) {
    body.setAttribute("data-error", kind || "datasource");
  }

  function setView(view) {
    body.setAttribute("data-view", view);
    viewButtons.forEach(function (btn) {
      var active = btn.getAttribute("data-view-btn") === view;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    });
    refreshSelection();
  }

  viewButtons.forEach(function (btn) {
    btn.addEventListener("click", function () {
      setView(btn.getAttribute("data-view-btn"));
    });
  });

  /* ---------- HTTP ------------------------------------------------------ */

  function errorText(payload, fallback) {
    if (payload && payload.error) {
      var err = payload.error;
      var text = (err.title || "") + "（" + (err.code || "") + "）：" + (err.message || "");
      if (err.remedy) {
        text += " 处置：" + err.remedy;
      }
      if (err.fields && err.fields.length) {
        text += " 字段：" + err.fields.map(function (f) {
          return f.field + " " + f.message;
        }).join("；");
      }
      return text;
    }
    return fallback || "请求失败";
  }

  function request(path, options) {
    return window.fetch(path, options || {}).then(function (response) {
      var contentType = response.headers.get("content-type") || "";
      if (contentType.indexOf("application/json") >= 0) {
        return response.json().then(function (payload) {
          if (!response.ok) {
            var error = new Error(errorText(payload, "HTTP " + response.status));
            error.payload = payload;
            error.status = response.status;
            throw error;
          }
          return payload;
        });
      }
      if (!response.ok) {
        var failure = new Error("HTTP " + response.status);
        failure.status = response.status;
        throw failure;
      }
      return response.text();
    });
  }

  function postJson(path, payload) {
    return request(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
  }

  /* ---------- 住院号与岗位 ----------------------------------------------- */

  var admissionField = document.querySelector(".search .field");
  var admissionInput = byId("admission-no");
  var admissionError = byId("admission-error");
  var searchForm = byId("search-form");
  var roleSelect = byId("role");
  var actorInput = byId("actor");

  function markFieldError(message) {
    if (!admissionField || !admissionError) {
      return;
    }
    admissionField.classList.add("is-error");
    admissionInput.setAttribute("aria-invalid", "true");
    admissionError.textContent = message;
    admissionError.hidden = false;
  }

  function clearFieldError() {
    if (!admissionField || !admissionError) {
      return;
    }
    admissionField.classList.remove("is-error");
    admissionInput.removeAttribute("aria-invalid");
    admissionError.textContent = "";
    admissionError.hidden = true;
  }

  function loadRoles() {
    return request(API + "/health").then(function (payload) {
      var roles = (payload.policy && payload.policy.roles) || [];
      if (!roleSelect) {
        return;
      }
      roleSelect.innerHTML = "";
      roles.forEach(function (name) {
        var option = document.createElement("option");
        option.value = name;
        option.textContent = name;
        roleSelect.appendChild(option);
      });
      if (roles.indexOf("住院收费处收费员") >= 0) {
        roleSelect.value = "住院收费处收费员";
      }
      var brandRole = byId("brand-role");
      if (brandRole && roleSelect.value) {
        brandRole.textContent = roleSelect.value;
      }
    }).catch(function () {
      /* 岗位表拿不到不挡查询：后端会按策略闸门拒绝，界面如实显示 */
    });
  }

  /* ---------- 五步进度 --------------------------------------------------- */

  var stepList = byId("step-progress");
  var STEP_NAMES = ["绑定", "执行匹配", "片段召回", "勾稽内涵", "退费建议"];

  function renderSteps() {
    if (!stepList) {
      return;
    }
    stepList.innerHTML = "";
    var done = 0;
    var failed = 0;
    STEP_NAMES.forEach(function (name) {
      var record = null;
      state.steps.forEach(function (item) {
        if (item.step === name) {
          record = item;
        }
      });
      var row = cloneTemplate("tpl-step");
      if (!row) {
        return;
      }
      var status = record ? record.status : "pending";
      if (status === "succeeded") {
        done += 1;
      }
      if (status === "failed") {
        failed += 1;
      }
      row.classList.add("is-" + status);
      setText(slot(row, "name"), name);
      setText(slot(row, "summary"), record ? (record.summary || record.error_message || "") : "等待中");
      stepList.appendChild(row);
    });
    renderStepMeter(done, failed);
  }

  /* 五步进度条：与步骤清单同源，aria-valuenow 给读屏，宽度走 CSS 变量 */
  function renderStepMeter(done, failed) {
    var meter = byId("step-meter");
    var fill = byId("step-meter-fill");
    if (!meter || !fill) {
      return;
    }
    var total = STEP_NAMES.length;
    meter.setAttribute("aria-valuenow", String(done));
    meter.setAttribute("aria-valuetext", "已完成 " + done + " / " + total + " 步");
    fill.style.setProperty("--step-progress", Math.round((done / total) * 100) + "%");
    meter.classList.toggle("is-failed", failed > 0);
    meter.classList.toggle("is-done", done === total && failed === 0);
  }

  function upsertStep(step, status, payload) {
    var found = false;
    state.steps.forEach(function (item) {
      if (item.step === step) {
        item.status = status;
        item.summary = (payload && (payload.summary || payload.message)) || item.summary;
        item.error_message = (payload && payload.message) || "";
        found = true;
      }
    });
    if (!found && step) {
      state.steps.push({
        step: step,
        status: status,
        summary: (payload && (payload.summary || payload.message)) || "",
        error_message: (payload && payload.message) || ""
      });
    }
    renderSteps();
  }

  /* ---------- 队列 ------------------------------------------------------- */

  var feeTbody = byId("fee-tbody");
  var queueCount = byId("queue-count");

  function renderQueue() {
    if (!feeTbody) {
      return;
    }
    feeTbody.innerHTML = "";
    state.queue.forEach(function (row) {
      var node = cloneTemplate("tpl-fee-row");
      if (!node) {
        return;
      }
      node.setAttribute("data-fee-line-id", row.fee_line_id);
      if (!row.selectable) {
        node.classList.add("is-disabled");
      }
      if (row.fee_line_id === state.selectedFeeLineId) {
        node.classList.add("is-selected");
        node.setAttribute("aria-current", "true");
      }
      var nameNode = slot(node, "name");
      setText(nameNode, row.item_name);
      if (nameNode) {
        nameNode.setAttribute("title", row.item_name);
      }
      var badge = slot(node, "badge");
      if (badge) {
        badge.className = badgeClass(row.badge);
        badge.textContent = row.status_label || row.verdict_label || "—";
      }
      var timeNode = slot(node, "time");
      setText(timeNode, shortTime(row.occurred_at));
      if (timeNode) {
        timeNode.setAttribute("title", fullTime(row.occurred_at));
      }
      setText(slot(node, "code"), row.item_code ? row.item_code + " · " + row.source_row_ref : row.source_row_ref);
      setText(slot(node, "amount"), row.amount ? Number(row.amount).toFixed(2) : "—");
      node.addEventListener("click", function () {
        selectFeeLine(row.fee_line_id);
      });
      node.addEventListener("keydown", function (event) {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          selectFeeLine(row.fee_line_id);
        }
      });
      feeTbody.appendChild(node);
    });
    if (queueCount) {
      queueCount.textContent = String(state.queue.length);
    }
  }

  function selectFeeLine(feeLineId) {
    state.selectedFeeLineId = feeLineId;
    renderQueue();
    renderCard();
    renderSheet();
  }

  /* ---------- 依据卡 ----------------------------------------------------- */

  var cardRoot = byId("evidence-card");

  function currentCard() {
    var found = null;
    state.cards.forEach(function (card) {
      if (card.fee_line_id === state.selectedFeeLineId) {
        found = card;
      }
    });
    return found;
  }

  function setRef(root, name, rowRef, detail) {
    var anchor = slot(root, name);
    if (!anchor) {
      return;
    }
    anchor.setAttribute("data-rowref", rowRef || "");
    var textNode = anchor.querySelector('[data-slot="' + name + '-text"]');
    setText(textNode, rowRef || "无出处");
    if (!rowRef) {
      anchor.classList.add("is-empty");
    } else {
      anchor.classList.remove("is-empty");
    }
    state.sourceDetails[name] = { rowRef: rowRef || "", detail: detail || {} };
  }

  function renderCard() {
    if (!cardRoot) {
      return;
    }
    var card = currentCard();
    if (!card) {
      return;
    }
    var basis = card.basis || {};
    var order = basis.order || {};
    var execution = basis.execution || {};
    var note = basis.note || {};

    setText(slot(cardRoot, "item-name"), card.item_name);
    setText(slot(cardRoot, "item-code"), card.item_code || "—");
    var charge = slot(cardRoot, "charge-type");
    setText(charge, "计费方式 " + (card.charge_type_display || card.charge_type || "未标注"));
    var crossDay = slot(cardRoot, "cross-day");
    if (crossDay) {
      crossDay.hidden = !card.cross_day;
    }
    var statusBadge = slot(cardRoot, "status-badge");
    if (statusBadge) {
      statusBadge.className = badgeClass(card.badge);
      statusBadge.textContent = card.status_label || card.verdict_label || "—";
    }
    setText(slot(cardRoot, "amount"), money(card.amount));

    setRef(cardRoot, "ref-fee", card.fee_source_row_ref, {
      "费用行号": card.fee_source_row_ref,
      "项目": card.item_name,
      "项目码": card.item_code,
      "金额": card.amount,
      "发生时间": fullTime(card.occurred_at)
    });

    setText(slot(cardRoot, "order-text"), order.text || "本次未回溯到医嘱");
    setText(slot(cardRoot, "order-no"), order.number || "—");
    setText(slot(cardRoot, "order-doctor"), order.doctor || "未标注");
    setText(
      slot(cardRoot, "matched-layers"),
      (card.matched_layers && card.matched_layers.length) ? card.matched_layers.join(" → ") : "—"
    );
    setText(slot(cardRoot, "order-basis"), card.basis_text || "—");
    setRef(cardRoot, "ref-order", order.ref || "", {
      "医嘱行号": order.ref,
      "医嘱号": order.number,
      "医嘱内容": order.text,
      "开立医师": order.doctor
    });

    setText(slot(cardRoot, "exec-time"), execution.time ? fullTime(execution.time) : "—");
    setText(slot(cardRoot, "exec-nurse"), execution.nurse || "未标注");
    setText(slot(cardRoot, "exec-dept"), execution.dept || "未标注");
    setText(slot(cardRoot, "exec-no"), execution.number || "—");
    setText(
      slot(cardRoot, "exec-basis"),
      card.execution_status_label
        ? "执行记录核实：" + card.execution_status_label + (card.cross_day ? "（跨自然日执行）" : "")
        : "—"
    );
    setRef(cardRoot, "ref-exec", execution.ref || "", {
      "执行行号": execution.ref,
      "执行记录号": execution.number,
      "执行时间": execution.time ? fullTime(execution.time) : "",
      "执行人": execution.nurse,
      "执行科室": execution.dept
    });

    var noteIsDocument = note.entity === "note";
    setText(
      slot(cardRoot, "note-text"),
      noteIsDocument && note.text ? "「" + note.text + "」" : "本次没有召回到病历文书片段"
    );
    setText(
      slot(cardRoot, "note-basis"),
      noteIsDocument
        ? "原文摘句来自同次住院的病历文书。"
        : "召回结果里没有文书片段：宁可空着，也不把费用行或医嘱当病历给出去。"
    );
    setRef(cardRoot, "ref-note", noteIsDocument ? (note.ref || "") : "", {
      "文书行号": note.ref,
      "片段": note.text
    });

    renderVerdict(card);
    renderCardExtra(card);
  }

  function renderVerdict(card) {
    var rules = card.rules || [];
    var category = card.category || {};
    var suggestion = card.suggestion || {};
    var flagged = rules.filter(function (rule) {
      return rule.verdict === "flag";
    });
    var undecidable = rules.filter(function (rule) {
      return rule.verdict === "undecidable";
    });

    var conclusion = "";
    if (card.verdict === "rejected") {
      conclusion = "拒判：" + (card.judgement || "无依据") + "。本层只判定依据能否回溯，不判定是否违规。";
    } else if (card.verdict === "ambiguous") {
      conclusion = "多条并列医嘱待人工指定，系统不自动取第一条。";
    } else if (flagged.length) {
      conclusion = flagged.map(function (rule) {
        return rule.rule_id + " " + (rule.reason || rule.detail || "");
      }).join("；");
    } else if (undecidable.length) {
      conclusion = undecidable.map(function (rule) {
        return rule.rule_id + " " + (rule.reason || rule.detail || "");
      }).join("；");
    } else {
      conclusion = "依据与口径均成立，未见疑点。";
    }
    setText(slot(cardRoot, "conclusion"), conclusion);

    var basisParts = [];
    rules.forEach(function (rule) {
      var evidence = rule.evidence || {};
      basisParts.push(
        rule.rule_id + "：" + (evidence["文件"] || "") + " · " + (evidence["文号"] || "") + " · " + (evidence["条款"] || "")
      );
    });
    if (category && category.label) {
      basisParts.push("归集口径：" + category.label + "（" + (category.status || "") + "）");
    } else if (category && category.status) {
      basisParts.push("归集口径：" + category.status);
    }
    if (suggestion && suggestion.recommendation_label) {
      basisParts.push("退费建议：" + suggestion.recommendation_label);
    }
    setText(slot(cardRoot, "verdict-basis"), basisParts.join(" ｜ ") || "—");

    var verdictBadge = slot(cardRoot, "verdict-badge");
    if (verdictBadge) {
      verdictBadge.className = badgeClass(card.badge);
      verdictBadge.textContent = card.status_label || card.verdict_label || "—";
    }
    var firstRule = rules.length ? rules[0] : null;
    setRef(cardRoot, "ref-rule", firstRule ? (firstRule.source_row_ref || "") : "", {
      "判定": firstRule ? firstRule.rule_id : "",
      "结论": firstRule ? firstRule.verdict : "",
      "理由": firstRule ? (firstRule.reason || firstRule.detail || "") : ""
    });
  }

  function renderCardExtra(card) {
    var box = byId("card-extra");
    var title = byId("card-extra-title");
    var list = byId("card-extra-list");
    if (!box || !title || !list) {
      return;
    }
    list.innerHTML = "";
    var rows = [];
    if (card.verdict === "ambiguous") {
      title.textContent = "并列候选医嘱（需人工指定，系统不自动取第一条）";
      (card.candidates || []).forEach(function (candidate) {
        var refs = candidate.source_row_refs || {};
        rows.push(
          "医嘱 " + (candidate.order_no || "—") +
          "（" + (refs.order || "无行号") + "）· 执行 " + (candidate.execution_no || "—") +
          "（" + (refs.execution || "无行号") + "）· 命中层 " +
          ((candidate.matched_layers || []).join(" → ") || "—")
        );
      });
    } else if (card.verdict === "rejected") {
      title.textContent = "拒判理由";
      (card.rejection_reasons || []).forEach(function (reason) {
        rows.push((reason.label || "") + "：" + (reason.detail || "") +
          (reason.source_row_ref ? "（" + reason.source_row_ref + "）" : ""));
      });
    }
    if (!rows.length) {
      box.hidden = true;
      return;
    }
    rows.forEach(function (text) {
      var item = document.createElement("li");
      item.textContent = text;
      list.appendChild(item);
    });
    box.hidden = false;
  }

  /* ---------- 住院整体判定 ----------------------------------------------- */

  function renderOverall() {
    var list = byId("overall-rules");
    if (!list) {
      return;
    }
    list.innerHTML = "";
    state.overallRules.forEach(function (rule) {
      var node = cloneTemplate("tpl-rule");
      if (!node) {
        return;
      }
      var badge = slot(node, "badge");
      var kind = rule.verdict === "flag" ? "warning" : (rule.verdict === "undecidable" ? "info" : "success");
      if (badge) {
        badge.className = badgeClass(kind);
        badge.textContent = rule.verdict === "flag" ? "疑点" : (rule.verdict === "undecidable" ? "不可判定" : "通过");
      }
      setText(slot(node, "rule-id"), rule.rule_id);
      setText(slot(node, "text"), rule.reason || rule.detail || "—");
      list.appendChild(node);
    });
  }

  /* ---------- 解释单抽屉 -------------------------------------------------- */

  var drawer = byId("drawer");
  var drawerClose = byId("drawer-close");
  var drawerToggle = byId("drawer-toggle");
  var sheetHost = byId("sheet-host");

  function setDrawer(open) {
    body.setAttribute("data-drawer", open ? "open" : "closed");
    if (drawerToggle) {
      drawerToggle.setAttribute("aria-expanded", open ? "true" : "false");
    }
  }

  if (drawerClose) {
    drawerClose.addEventListener("click", function () {
      setDrawer(false);
    });
  }
  if (drawerToggle) {
    drawerToggle.addEventListener("click", function () {
      setDrawer(body.getAttribute("data-drawer") !== "open");
    });
  }

  function renderSheet() {
    if (!sheetHost) {
      return;
    }
    var card = currentCard();
    if (!card) {
      return;
    }
    var basis = card.basis || {};
    var order = basis.order || {};
    var execution = basis.execution || {};
    var note = basis.note || {};
    var category = card.category || {};
    setText(
      slot(sheetHost, "sheet-sub"),
      "费用行 " + (card.fee_source_row_ref || "—") + " · 住院号 " + (state.admissionHashPrefix || "已掩码")
    );
    setText(slot(sheetHost, "sheet-item"), card.item_name);
    setText(slot(sheetHost, "sheet-amount"), money(card.amount));
    setText(slot(sheetHost, "sheet-time"), fullTime(card.occurred_at));
    setText(
      slot(sheetHost, "sheet-order"),
      order.ref ? order.ref + "（" + (order.number || "—") + "）" : "本次未回溯到医嘱"
    );
    setText(
      slot(sheetHost, "sheet-exec"),
      execution.ref
        ? execution.ref + "（" + (execution.nurse || "未标注") + " · " + fullTime(execution.time) + "）"
        : "未见执行记录"
    );
    setText(
      slot(sheetHost, "sheet-note"),
      note.entity === "note" && note.ref ? note.ref : "未召回到病历文书片段"
    );
    setText(
      slot(sheetHost, "sheet-category"),
      category.label ? category.label + "（" + (category.status || "") + "）" : (category.status || "字典未覆盖")
    );
    setText(slot(sheetHost, "sheet-conclusion"), card.status_label || card.verdict_label || "—");
    setText(
      slot(sheetHost, "sheet-suggestion"),
      (card.recommendation_label || "—") + (card.recommendation_note ? "：" + card.recommendation_note : "")
    );
  }

  /* ---------- 勾选区 ----------------------------------------------------- */

  var selectionList = byId("selection-list");
  var countEl = byId("selected-count");
  var amountEl = byId("selected-amount");
  var submitBtn = byId("submit-refund");
  var approver = byId("approver");
  var reasonInput = byId("refund-reason");

  function selectedBoxes() {
    if (!selectionList) {
      return [];
    }
    return Array.prototype.slice.call(
      selectionList.querySelectorAll("input[type=checkbox]")
    ).filter(function (box) {
      return box.checked;
    });
  }

  /* 窄屏（≤390）只读查看：能看依据、能导出解释单，不能提交退费 */
  var READONLY_WIDTH = 390;

  function isReadOnly() {
    return window.innerWidth <= READONLY_WIDTH;
  }

  function applyReadOnly() {
    var readOnly = isReadOnly();
    body.setAttribute("data-readonly", readOnly ? "true" : "false");
    refreshSelection();
  }

  function refreshSelection() {
    var boxes = selectedBoxes();
    var total = boxes.reduce(function (sum, box) {
      return sum + Number(box.getAttribute("data-amount") || 0);
    }, 0);

    if (countEl) {
      countEl.textContent = String(boxes.length);
    }
    if (amountEl) {
      amountEl.textContent = "¥" + total.toFixed(2);
    }

    /* 禁用态：没勾选条目、或当前不是「满数据」视图时，都不允许提交。 */
    var ready = body.getAttribute("data-view") === "ready" && Boolean(state.sessionId);
    if (submitBtn) {
      submitBtn.disabled = boxes.length === 0 || !ready || isReadOnly();
    }
    return { count: boxes.length, total: total };
  }

  function renderSelection() {
    if (!selectionList) {
      return;
    }
    selectionList.innerHTML = "";
    state.queue.forEach(function (row) {
      var node = cloneTemplate("tpl-selection-item");
      if (!node) {
        return;
      }
      var box = slot(node, "box");
      if (box) {
        box.setAttribute("data-fee-line-id", row.fee_line_id);
        box.setAttribute("data-amount", row.amount || "0");
        box.disabled = !row.selectable;
        box.checked = false;
      }
      setText(slot(node, "text"), row.item_name);
      setText(slot(node, "amount"), money(row.amount));
      setText(slot(node, "ref"), row.source_row_ref);
      var why = slot(node, "why");
      if (why && !row.selectable) {
        why.hidden = false;
        why.textContent = row.not_selectable_reason || "不可提交";
      }
      selectionList.appendChild(node);
    });
    refreshSelection();
  }

  if (selectionList) {
    selectionList.addEventListener("change", refreshSelection);
  }

  function selectionItems() {
    return selectedBoxes().map(function (box) {
      var id = box.getAttribute("data-fee-line-id");
      var row = null;
      state.queue.forEach(function (item) {
        if (item.fee_line_id === id) {
          row = item;
        }
      });
      if (!row) {
        return null;
      }
      return {
        fee_line_id: row.fee_line_id,
        basis_fingerprint: row.basis_fingerprint,
        item_code: row.item_code || "",
        item_name: row.item_name || "",
        amount: row.amount || "",
        source_row_ref: row.source_row_ref || "",
        occurred_at: row.occurred_at || "",
        charge_type: row.charge_type || ""
      };
    }).filter(function (item) {
      return item !== null;
    });
  }

  /* ---------- 归因主路径 -------------------------------------------------- */

  function setStreamText(text) {
    var node = byId("stream-text");
    if (node) {
      node.textContent = text;
    }
  }

  function closeStream() {
    if (state.source) {
      state.source.close();
      state.source = null;
    }
  }

  function applyEvidence(payload) {
    state.cards = payload.cards || [];
    state.queue = payload.queue || [];
    state.overallRules = payload.overall_rules || [];
    state.notice = payload.notice || {};
    state.attributionState = payload.attribution_state || "";
    state.admissionHashPrefix = (payload.admission_hash || "").slice(0, 8);
    if (payload.steps && payload.steps.length) {
      state.steps = payload.steps;
    }
    if (!state.selectedFeeLineId && state.queue.length) {
      state.selectedFeeLineId = state.queue[0].fee_line_id;
    }
    renderSteps();
    renderQueue();
    renderOverall();
    renderSelection();
    renderCard();
    renderSheet();

    if (!state.queue.length) {
      if (state.attributionState && state.attributionState !== "数据可用") {
        showErrorState("datasource", state.notice.title || "本次无数据", "DATA_SOURCE_UNAVAILABLE",
          state.notice.detail || "没有用旧缓存冒充新数据。",
          state.notice.remedy || "先跑 doctor 自检确认凭据位与列名指纹，再重试。");
      } else {
        /* 查到了这次住院，但一条费用行都没有 —— 不是「未查询」 */
        setEmptyVariant("no-fees");
        setView("empty");
      }
      return;
    }
    /* 有费用行：全部绑定成功且没有建议退费的条目时，勾选区给「全部绑定成功」空态 */
    var suggested = state.queue.filter(function (row) {
      return row.recommendation === "refund";
    }).length;
    setEmptyVariant(suggested === 0 ? "all-bound" : "none");
    setView("ready");
  }

  function showErrorState(kind, title, code, detail, next) {
    setErrorVariant(kind || "datasource");
    if (kind === "basis") {
      setText(byId("queue-basis-title"), title || "依据不完整，本次不出具解释");
      setText(byId("queue-basis-code"), code || "");
      setText(byId("queue-basis-desc"), detail ? "：" + detail : "");
      setText(byId("queue-basis-next"), next ? "处置：" + next : "");
      setText(byId("stage-basis-title"), title || "依据不完整，本次不出具解释");
      setText(byId("stage-basis-code"), code || "");
      setText(byId("stage-basis-desc"), detail ? "：" + detail : "");
      setText(byId("stage-basis-next"), next ? "处置：" + next : "");
    } else {
      setText(byId("queue-error-title"), title || "本次没有出结论");
      setText(byId("queue-error-code"), code || "");
      setText(byId("queue-error-desc"), detail ? "：" + detail : "");
      setText(byId("queue-error-next"), next ? "处置：" + next : "");
      setText(byId("stage-error-title"), title || "本次没有出结论");
      setText(byId("stage-error-code"), code || "");
      setText(byId("stage-error-desc"), detail ? "：" + detail : "");
      setText(byId("stage-error-next"), next ? "处置：" + next : "");
    }
    setView("error");
  }

  function loadEvidence() {
    if (!state.sessionId) {
      return Promise.resolve();
    }
    return request(API + "/attribution/" + encodeURIComponent(state.sessionId) + "/evidence")
      .then(function (payload) {
        applyEvidence(payload);
        setStreamText("五步已完成 · " + (payload.fee_line_count || 0) + " 笔费用行");
        return loadPending();
      })
      .catch(function (error) {
        var payload = error.payload || {};
        var err = payload.error || {};
        /* 取数已经成功、只是依据拼不出来 → 依据不完整，不是数据源不可用 */
        showErrorState("basis", err.title || "取依据失败", err.code || "BASIS_INCOMPLETE",
          err.message || error.message,
          err.remedy || "带错误码找信息科核对取数范围；缺依据的单子不会出具，也不会提交退费。");
        showToast(error.message, true);
      });
  }

  function waitForTerminal() {
    var deadline = Date.now() + 30000;
    function poll() {
      return request(API + "/attribution/" + encodeURIComponent(state.sessionId))
        .then(function (payload) {
          if (["completed", "partial", "failed"].indexOf(payload.status) >= 0) {
            return loadEvidence();
          }
          if (Date.now() > deadline) {
            showToast("归因超过 30 秒仍未结束，请稍后刷新查看。", true);
            return null;
          }
          return new Promise(function (resolve) {
            window.setTimeout(function () {
              resolve(poll());
            }, 300);
          });
        })
        .catch(function (error) {
          showToast(error.message, true);
          return null;
        });
    }
    return poll();
  }

  function subscribeEvents(eventsUrl) {
    if (!window.EventSource) {
      return false;
    }
    var source = new window.EventSource(eventsUrl);
    state.source = source;

    source.addEventListener("step", function (event) {
      var payload = JSON.parse(event.data);
      state.lastEventId = payload.id || state.lastEventId;
      upsertStep(payload.step, payload.status, payload.payload || {});
      setStreamText("正在跑：" + payload.step);
    });

    source.addEventListener("error", function (event) {
      if (!event.data) {
        /* 连接层面的 error：交给下面的 onerror 兜底 */
        return;
      }
      var payload = JSON.parse(event.data);
      var body = payload.payload || {};
      upsertStep(payload.step, "failed", { message: body.message || body.error_type || "该步失败" });
      showToast(
        (payload.step || "某一步") + "失败（" + (body.error_type || "") + "）：" + (body.message || "") +
        "。其余步骤照常进行。",
        true
      );
    });

    source.addEventListener("session", function (event) {
      var payload = JSON.parse(event.data);
      closeStream();
      setStreamText("归因结束：" + payload.status);
      loadEvidence();
    });

    source.onerror = function () {
      closeStream();
      waitForTerminal();
    };
    return true;
  }

  function runAttribution() {
    var value = (admissionInput.value || "").trim();
    if (!value) {
      markFieldError("请先输入住院号，再开始归因");
      return;
    }
    if (!/^ZY\d{6,12}$/.test(value)) {
      markFieldError("住院号应为 ZY + 6–12 位数字，当前写法无法在 HIS 中定位到这次住院");
      return;
    }
    clearFieldError();
    closeStream();
    hideFeedback();
    state.pending = [];
    renderPending([]);
    state.sessionId = "";
    state.queue = [];
    state.cards = [];
    state.overallRules = [];
    state.steps = [];
    state.selectedFeeLineId = "";
    state.admissionNo = value;
    renderSteps();
    renderQueue();
    renderSelection();
    setView("loading");
    setStreamText("正在取数…");

    postJson(API + "/attribution", {
      admission_no: value,
      role: (roleSelect && roleSelect.value) || "住院收费处收费员",
      actor: (actorInput && actorInput.value) || "",
      stay_days_mode: "charge"
    }).then(function (payload) {
      state.sessionId = payload.session_id;
      state.attributionState = payload.attribution_state || "";
      if (state.attributionState && state.attributionState !== "数据可用") {
        var notice = payload.notice || {};
        showErrorState("datasource", notice.title || "本次无数据", "DATA_SOURCE_UNAVAILABLE",
          notice.detail || "", notice.remedy || "先跑 doctor 自检确认凭据位与列名指纹，再重试。");
        setStreamText("数据源不可用，未出结论");
        return null;
      }
      if (!subscribeEvents(payload.events_url)) {
        return waitForTerminal();
      }
      return null;
    }).catch(function (error) {
      var payload = error.payload || {};
      var err = payload.error || {};
      /* 归因都发不起来（凭据 / 网络 / 视图列名）→ 数据源不可用这一档 */
      showErrorState("datasource", err.title || "发起归因失败", err.code || "",
        err.message || error.message, err.remedy || "先跑 doctor 自检确认凭据位与列名指纹，再重试。");
      setStreamText("发起归因失败");
      showToast(error.message, true);
    });
  }

  if (searchForm) {
    searchForm.addEventListener("submit", function (event) {
      event.preventDefault();
      runAttribution();
    });
  }
  if (admissionInput) {
    admissionInput.addEventListener("input", clearFieldError);
  }

  /* ---------- 提交反馈：成功带回收执号 / 失败带错误码 / 待办标红 ---------- */

  var feedbackBox = byId("submit-feedback");
  var successBox = byId("submit-success");
  var errorBox = byId("submit-error");
  var pendingList = byId("pending-list");

  function showFeedback(which) {
    if (!feedbackBox) {
      return;
    }
    feedbackBox.hidden = false;
    if (successBox) {
      successBox.hidden = which !== "success";
    }
    if (errorBox) {
      errorBox.hidden = which !== "error";
    }
  }

  function hideFeedback() {
    if (feedbackBox) {
      feedbackBox.hidden = true;
    }
    if (successBox) {
      successBox.hidden = true;
    }
    if (errorBox) {
      errorBox.hidden = true;
    }
  }

  function showSubmitSuccess(outcome) {
    setText(byId("submit-receipt"), outcome.receipt_no || "（未返回）");
    setText(byId("submit-duplicate"), outcome.duplicate ? "（重复提交，未产生第二张单）" : "");
    showFeedback("success");
  }

  function showSubmitError(title, code, detail, next) {
    setText(byId("submit-error-title"), title || "退费申请没有送出去");
    setText(byId("submit-error-code"), code || "SUBMIT_FAILED");
    setText(byId("submit-error-desc"), detail ? "：" + detail : "");
    setText(byId("submit-error-next"), next ? "处置：" + next : "");
    showFeedback("error");
  }

  function renderPending(rows) {
    if (!pendingList) {
      return;
    }
    pendingList.innerHTML = "";
    (rows || []).forEach(function (row) {
      var node = cloneTemplate("tpl-pending");
      if (!node) {
        return;
      }
      if (row.highlight !== "danger") {
        node.classList.add("is-warning");
      }
      setText(slot(node, "id"), row.pending_id);
      setText(slot(node, "reason"), row.reason_text || row.reason_code || "出站未成功");
      setText(slot(node, "items"), row.item_count);
      setText(slot(node, "amount"), row.amount_total ? "¥" + row.amount_total : "—");
      setText(slot(node, "attempts"), row.attempts);
      setText(slot(node, "masked"), row.masked_admission || "住院号已掩码");
      setText(slot(node, "next"), row.next_action ? "处置：" + row.next_action : "");
      pendingList.appendChild(node);
    });
    if (feedbackBox && (rows || []).length) {
      feedbackBox.hidden = false;
    }
  }

  /* 待办队列从服务端取（落盘的 pending_writeback），不是前端自己记一份 */
  function loadPending() {
    if (!state.sessionId) {
      return Promise.resolve();
    }
    return request(API + "/attribution/" + encodeURIComponent(state.sessionId) + "/pending")
      .then(function (payload) {
        state.pending = payload.pending || [];
        renderPending(state.pending);
      })
      .catch(function () {
        /* 待办取不到不影响主流程：提交反馈里已经带了这张单的错误码 */
      });
  }

  /* ---------- 提交退费（select → authorize → submit） --------------------- */

  function submitRefund() {
    var picked = selectedBoxes();
    if (picked.length === 0) {
      showToast("请先勾选需要退费的条目", true);
      return;
    }
    if (isReadOnly()) {
      showToast("窄屏只读查看：请在宽屏上提交退费申请", true);
      return;
    }
    if (!approver || !approver.value.trim()) {
      showToast("退费申请需组长授权后才能提交", true);
      if (approver) {
        approver.focus();
      }
      return;
    }
    if (!reasonInput || !reasonInput.value.trim()) {
      showToast("退费申请必须写明理由", true);
      if (reasonInput) {
        reasonInput.focus();
      }
      return;
    }

    var items = selectionItems();
    var operator = (actorInput && actorInput.value) || "收费员";
    var approverName = approver.value.trim();
    var reason = reasonInput.value.trim();
    var url = API + "/attribution/" + encodeURIComponent(state.sessionId) + "/selection";

    submitBtn.classList.add("is-loading");
    submitBtn.disabled = true;
    var originalText = submitBtn.textContent;
    submitBtn.textContent = "提交中…";

    postJson(url, { action: "select", actor: operator, items: items })
      .then(function () {
        return postJson(url, { action: "authorize", actor: approverName, items: items });
      })
      .then(function () {
        return postJson(url, {
          action: "submit",
          actor: operator,
          approver: approverName,
          reason: reason,
          items: items
        });
      })
      .then(function (payload) {
        var outcome = payload.outcome || {};
        submitBtn.classList.remove("is-loading");
        submitBtn.textContent = originalText;
        refreshSelection();
        if (outcome.receipt_no) {
          showSubmitSuccess(outcome);
          showToast(
            "退费申请已提交，回执号 " + outcome.receipt_no +
            (outcome.duplicate ? "（重复提交，未产生第二张单）" : ""),
            false
          );
        } else {
          /* 没拿到回执号就是没送出去：落到待办队列，界面标红 */
          showSubmitError("退费申请没有送出去", outcome.error_code || "SUBMIT_FAILED",
            outcome.message || "", outcome.next_action || "");
          showToast("退费申请没有送出去（" + (outcome.error_code || "") + "），已进待办队列", true);
        }
        return loadPending();
      })
      .catch(function (error) {
        submitBtn.classList.remove("is-loading");
        submitBtn.textContent = originalText;
        refreshSelection();
        var payload = error.payload || {};
        var err = payload.error || {};
        showSubmitError(err.title || "退费申请没有送出去", err.code || "SUBMIT_FAILED",
          err.message || error.message, err.remedy || "");
        showToast(error.message, true);
      });
  }

  if (submitBtn) {
    submitBtn.addEventListener("click", submitRefund);
  }

  /* ---------- 打印与导出 -------------------------------------------------- */

  var printBtn = byId("btn-print");
  var exportBtn = byId("btn-export");
  var exportDept = byId("export-dept");

  if (printBtn) {
    printBtn.addEventListener("click", function () {
      window.print();
    });
  }

  if (exportBtn) {
    exportBtn.addEventListener("click", function () {
      var card = currentCard();
      if (!card || !state.sessionId) {
        showToast("先选一笔费用，再导出解释单", true);
        return;
      }
      var dept = (exportDept && exportDept.value) || "";
      var url = API + "/attribution/" + encodeURIComponent(state.sessionId) +
        "/explanation?fee_line_id=" + encodeURIComponent(card.fee_line_id) +
        "&fmt=html&dept=" + encodeURIComponent(dept);
      window.fetch(url).then(function (response) {
        var contentType = response.headers.get("content-type") || "";
        if (!response.ok) {
          if (contentType.indexOf("application/json") >= 0) {
            return response.json().then(function (payload) {
              throw new Error(errorText(payload, "导出失败"));
            });
          }
          throw new Error("导出失败（HTTP " + response.status + "）");
        }
        return response.blob();
      }).then(function (blob) {
        var link = document.createElement("a");
        var objectUrl = window.URL.createObjectURL(blob);
        link.href = objectUrl;
        link.download = "explanation-" + (state.admissionHashPrefix || "masked") + ".html";
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        window.URL.revokeObjectURL(objectUrl);
        showToast("解释单已导出（住院号与姓名已掩码）", false);
      }).catch(function (error) {
        showToast(error.message, true);
      });
    });
  }

  /* ---------- 出处与自检对话框 -------------------------------------------- */

  var sourceDialog = byId("source-dialog");
  var sourceRef = byId("source-dialog-ref");
  var sourceFacts = byId("source-dialog-facts");

  document.addEventListener("click", function (event) {
    var anchor = event.target.closest ? event.target.closest("a.rowref") : null;
    if (!anchor) {
      return;
    }
    event.preventDefault();
    var name = anchor.getAttribute("data-slot");
    var detail = state.sourceDetails[name] || {};
    setText(sourceRef, detail.rowRef || anchor.getAttribute("data-rowref") || "无出处");
    if (sourceFacts) {
      sourceFacts.innerHTML = "";
      Object.keys(detail.detail || {}).forEach(function (key) {
        var value = detail.detail[key];
        if (!value) {
          return;
        }
        var row = document.createElement("div");
        var dt = document.createElement("dt");
        var dd = document.createElement("dd");
        dt.textContent = key;
        dd.textContent = String(value);
        row.appendChild(dt);
        row.appendChild(dd);
        sourceFacts.appendChild(row);
      });
    }
    if (sourceDialog && typeof sourceDialog.showModal === "function") {
      sourceDialog.showModal();
    }
  });

  var doctorDialog = byId("doctor-dialog");
  var doctorList = byId("doctor-dialog-list");

  function showDoctor() {
    request(API + "/health").then(function (payload) {
      if (!doctorList) {
        return;
      }
      doctorList.innerHTML = "";
      (payload.checks || []).forEach(function (check) {
        var item = document.createElement("li");
        item.textContent = "[" + (check.status || "") + "] " + (check.name || "") + "：" + (check.detail || check.remedy || "");
        doctorList.appendChild(item);
      });
      if (doctorDialog && typeof doctorDialog.showModal === "function") {
        doctorDialog.showModal();
      }
    }).catch(function (error) {
      showToast(error.message, true);
    });
  }

  /* ---------- 空态 / 错态动作 --------------------------------------------- */

  document.addEventListener("click", function (event) {
    var target = event.target.closest ? event.target.closest("[data-action]") : null;
    if (!target) {
      return;
    }
    var action = target.getAttribute("data-action");
    if (action === "refetch") {
      if (state.admissionNo) {
        runAttribution();
      } else {
        admissionInput.focus();
      }
    } else if (action === "focus-admission") {
      admissionInput.focus();
      admissionInput.select();
    } else if (action === "focus-queue") {
      var firstRow = document.querySelector(".fee-row");
      if (firstRow) {
        firstRow.focus();
      }
    } else if (action === "show-doctor") {
      showDoctor();
    } else if (action === "open-drawer") {
      setDrawer(true);
    } else if (action === "retry-submit") {
      submitRefund();
    } else if (action === "dismiss-feedback") {
      hideFeedback();
    }
  });

  /* ---------- 初始化 ----------------------------------------------------- */

  renderSteps();
  setDrawer(false);
  setEmptyVariant(body.getAttribute("data-empty") || "idle");
  setErrorVariant(body.getAttribute("data-error") || "datasource");
  setView(body.getAttribute("data-view") || "empty");
  applyReadOnly();
  window.addEventListener("resize", applyReadOnly);
  window.addEventListener("resize", syncToastLift);
  syncToastLift();
  loadRoles();
})();
