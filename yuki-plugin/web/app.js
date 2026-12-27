(function () {
  "use strict";

  var ui = window.YukiUI || null;
  if (ui && typeof ui.autoEnhance === "function") {
    try { ui.autoEnhance(document.body); } catch (_) {}
  }
  var client = ui && typeof ui.createPluginClient === "function"
    ? ui.createPluginClient("hiro-apple-music")
    : null;

  function $(id) { return document.getElementById(id); }

  function make(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clear(node) {
    while (node && node.firstChild) node.removeChild(node.firstChild);
  }

  function fmtBytes(bytes) {
    var n = Number(bytes) || 0;
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    if (n < 1024 * 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + " MB";
    return (n / (1024 * 1024 * 1024)).toFixed(2) + " GB";
  }

  function setMsg(text, cls) {
    var node = $("msg");
    node.textContent = text || "";
    node.className = "msg" + (cls ? " " + cls : "");
  }

  function addItem(box, label, value) {
    var item = make("div", "kv-item");
    item.appendChild(make("div", "kv-label", label));
    item.appendChild(make("div", "kv-value", value));
    box.appendChild(item);
  }

  function render(data) {
    var box = $("kvBox");
    clear(box);
    var h = (data && data.bridge) || {};
    var cache = h.cache || {};
    addItem(box, "服务", (h.service || "hiro-bridge") + " v" + (h.version || "—"));
    addItem(box, "Hiro 可执行文件", h.hiro_available ? (h.hiro_version || "可用") : "未找到（请检查 Bridge 容器）");
    addItem(box, "Apple 登录会话", h.state_ready ? "已就绪" : "未就绪：请先在 Bridge 容器内完成 hiro login");
    addItem(box, "搜索商店 / 默认音质", String(h.search_country || "—") + " / " + String(h.default_quality || "—"));
    addItem(box, "并发下载数", String(h.workers === undefined ? "—" : h.workers));
    addItem(box, "缓存文件", (cache.ready_jobs || 0) + " 首 · " + fmtBytes(cache.ready_bytes || 0) + " / " + fmtBytes(cache.max_bytes || 0));
    addItem(box, "插件当前配置", (data.search_country || "—") + " / " + (data.default_quality || "—"));
    addItem(box, "Bridge 地址", data.bridge_url || "—");
  }

  function unwrapDispatch(body, fallbackErr) {
    if (!body || typeof body !== "object") {
      throw new Error(fallbackErr || "插件返回了空响应");
    }
    if (body.ok === false) {
      throw new Error((body.error && body.error.message) || body.message || fallbackErr || "插件调用失败");
    }
    // Yuki POST /api/plugins/{id}/dispatch 返回 { ok: true, response: { ok: true, data: {...}, error?: ... } }
    // 同时兼容直接返回 { ok: true, data: {...} } 的响应格式
    var pr = (body.response && typeof body.response === "object") ? body.response : body;
    if (pr.ok !== true) {
      throw new Error((pr.error && pr.error.message) || pr.message || fallbackErr || "插件执行失败");
    }
    return (pr.data && typeof pr.data === "object") ? pr.data : {};
  }

  async function callAction(action, payload, fallbackErr) {
    if (!client) {
      throw new Error("YukiUI 宿主客户端尚未就绪，请刷新页面重试");
    }
    var body = await client.dispatch(action, payload || {});
    return unwrapDispatch(body, fallbackErr);
  }

  async function loadHealth() {
    if (!client) {
      setMsg("YukiUI 宿主客户端尚未就绪，请刷新页面重试", "err");
      $("statusBadge").textContent = "插件未就绪";
      return;
    }
    $("refreshBtn").disabled = true;
    $("statusBadge").textContent = "正在检测…";
    setMsg("正在连接 Hiro Bridge…", "");
    try {
      var data = await callAction("source.health", {}, "健康检查失败");
      render(data);
      var h = data.bridge || {};
      if (!h.hiro_available) {
        $("statusBadge").textContent = "Hiro 不可用";
        setMsg("Bridge 已连接，但找不到 Hiro 可执行文件。请检查 Bridge 容器是否安装了 Hiro，或 HIRO_BIN 配置。", "warn");
      } else if (!h.state_ready) {
        $("statusBadge").textContent = "等待 Hiro 登录";
        setMsg("Bridge 与 Hiro 可用，但尚未发现登录会话（session.json）。请先在 Bridge 容器内执行 hiro device new 与 hiro login。", "warn");
      } else {
        $("statusBadge").textContent = "Bridge 已就绪";
        setMsg("Hiro Bridge 已连接，Apple Music 会话已就绪。请到 Yuki「发现」页选择本音源开始搜索。", "ok");
      }
    } catch (err) {
      clear($("kvBox"));
      $("kvBox").appendChild(make("div", "empty", "无法连接 Hiro Bridge。请检查插件配置中的 bridge_url、bridge_token，以及 Bridge 容器是否正在运行。"));
      $("statusBadge").textContent = "Bridge 不可达";
      setMsg("健康检查失败：" + (err && err.message ? err.message : String(err)), "err");
    } finally {
      $("refreshBtn").disabled = false;
    }
  }


  // ---------------- 歌手订阅 ----------------
  var subsState = { artists: [] };

  function subsMsg(text, cls) {
    var node = $("subsMsg");
    if (!node) return;
    node.textContent = text || "";
    node.className = "msg" + (cls ? " " + cls : "");
  }

  function renderSubsSearch(items) {
    var box = $("subsSearchResults");
    if (!box) return;
    clear(box);
    if (!items || !items.length) {
      box.appendChild(make("div", "empty", "没有找到匹配的歌手"));
      return;
    }
    items.forEach(function (it) {
      var row = make("div", "subs-row");
      var label = make("span", "grow", (it.name || "未知") + " · ID " + (it.artist_id || "?") + (it.genre ? " · " + it.genre : ""));
      var btn = make("button", "yk-btn yk-btn-primary yk-btn-sm", "订阅");
      btn.type = "button";
      btn.addEventListener("click", function () {
        $("subsArtistId").value = it.artist_id || "";
        $("subsArtistName").value = it.name || "";
        addSubscription();
      });
      row.appendChild(label);
      row.appendChild(btn);
      box.appendChild(row);
    });
  }

  function renderSubsList(items) {
    var box = $("subsList");
    if (!box) return;
    clear(box);
    if (!items || !items.length) {
      box.appendChild(make("div", "empty", "还没有订阅歌手。搜索并订阅一个歌手开始。"));
      return;
    }
    items.forEach(function (it) {
      var row = make("div", "subs-row");
      var info = (it.name || it.artist_id) + " · 共 " + (it.total || 0) + " 首 · 待下载 " + (it.pending || 0) + " · 已入库 " + (it.imported || 0);
      row.appendChild(make("span", "grow", info));
      var syncBtn = make("button", "yk-btn yk-btn-secondary yk-btn-sm", "同步");
      syncBtn.type = "button";
      syncBtn.addEventListener("click", function () { syncSubscription(it.artist_id); });
      var rmBtn = make("button", "yk-btn yk-btn-secondary yk-btn-sm", "取消订阅");
      rmBtn.type = "button";
      rmBtn.addEventListener("click", function () { removeSubscription(it.artist_id); });
      row.appendChild(syncBtn);
      row.appendChild(rmBtn);
      box.appendChild(row);
    });
  }

  async function loadSubscriptions() {
    try {
      var d = await callAction("subscriptions.list", {}, "读取订阅失败");
      var items = Array.isArray(d.items) ? d.items : [];
      renderSubsList(items);
      var badge = $("subsBadge");
      if (badge) badge.textContent = "已订阅 " + items.length + " 位歌手";
    } catch (err) {
      subsMsg("读取订阅失败：" + (err && err.message ? err.message : String(err)), "err");
    }
  }

  async function searchArtists() {
    var q = ($("subsQuery").value || "").trim();
    if (!q) { subsMsg("请输入歌手名", "warn"); return; }
    subsMsg("正在搜索歌手…", "");
    try {
      var d = await callAction("subscriptions.search_artists", { query: q, limit: 15 }, "搜索失败");
      var items = Array.isArray(d.items) ? d.items : [];
      renderSubsSearch(items);
      subsMsg(items.length ? "搜索完成，找到 " + items.length + " 位歌手，点击结果右侧的「订阅」。" : "未找到匹配的歌手，请换个关键词或直接填写 Apple 艺人 ID。", items.length ? "ok" : "warn");
    } catch (err) {
      subsMsg("搜索失败：" + (err && err.message ? err.message : String(err)), "err");
    }
  }

  var subsBusy = false;

  async function finishSyncLoop(artistId, artistName, firstData) {
    var d = firstData || {};
    var totalNew = Number(d.new_tracks || 0);
    var rounds = 0;
    while (!d.done && Number(d.remaining_albums || 0) > 0 && rounds < 30) {
      rounds += 1;
      subsMsg(
        "正在分批拉取「" + artistName + "」专辑曲目：" +
        (d.synced_albums || 0) + "/" + (d.total_albums || "?") +
        "（已收录 " + (d.catalog_tracks || 0) + " 首）…",
        ""
      );
      await loadSubscriptions();
      var prevRemaining = Number(d.remaining_albums || 0);
      d = await callAction("subscriptions.sync_now", { artist_id: artistId, batch_albums: 15 }, "续传同步失败");
      totalNew += Number(d.new_tracks || 0);
      if (Number(d.batch_synced || 0) <= 0 && Number(d.remaining_albums || 0) >= prevRemaining) {
        break;
      }
    }
    return { last: d, totalNew: totalNew };
  }

  async function addSubscription() {
    if (subsBusy) return;
    var aid = ($("subsArtistId").value || "").trim();
    var name = ($("subsArtistName").value || "").trim();
    if (!aid) { subsMsg("请先搜索并选择歌手，或填写 Apple 艺人 ID", "warn"); return; }
    subsBusy = true;
    if ($("subsAddBtn")) $("subsAddBtn").disabled = true;
    subsMsg("正在订阅并拉取首批专辑目录…", "");
    try {
      var first = await callAction("subscriptions.add", {
        artist_id: aid,
        name: name || undefined,
        include_singles: Boolean($("subsSingles").checked),
        batch_albums: 15,
      }, "订阅失败");
      var label = first.name || name || aid;
      var res = await finishSyncLoop(aid, label, first);
      var d = res.last;
      var partial = (!d.done && Number(d.remaining_albums || 0) > 0)
        ? "（仍有 " + d.remaining_albums + " 张专辑未拉完，可点「同步」继续）"
        : "";
      subsMsg(
        "已订阅「" + label + "」：" + (d.synced_albums || 0) + "/" + (d.total_albums || 0) +
        " 张专辑，目录 " + (d.catalog_tracks || 0) + " 首，新增 " + res.totalNew +
        " 首，待下载 " + (d.pending || 0) + " 首。" + partial,
        partial ? "warn" : "ok"
      );
      await loadSubscriptions();
    } catch (err) {
      subsMsg("订阅失败：" + (err && err.message ? err.message : String(err)), "err");
      await loadSubscriptions();
    } finally {
      subsBusy = false;
      if ($("subsAddBtn")) $("subsAddBtn").disabled = false;
    }
  }

  async function syncSubscription(artistId) {
    if (subsBusy) return;
    subsBusy = true;
    subsMsg("正在同步该歌手的专辑与新发行…", "");
    try {
      var first = await callAction("subscriptions.sync_now", { artist_id: artistId, batch_albums: 15 }, "同步失败");
      var label = first.name || artistId;
      var res = await finishSyncLoop(artistId, label, first);
      var d = res.last;
      var partial = (!d.done && Number(d.remaining_albums || 0) > 0)
        ? "（仍有 " + d.remaining_albums + " 张专辑未拉完，可再点「同步」继续）"
        : "";
      subsMsg(
        "同步完成「" + label + "」：" + (d.synced_albums || 0) + "/" + (d.total_albums || 0) +
        " 张专辑，目录 " + (d.catalog_tracks || 0) + " 首，新增 " + res.totalNew + " 首。" + partial,
        partial ? "warn" : "ok"
      );
      await loadSubscriptions();
    } catch (err) {
      subsMsg("同步失败：" + (err && err.message ? err.message : String(err)), "err");
      await loadSubscriptions();
    } finally {
      subsBusy = false;
    }
  }

  async function removeSubscription(artistId) {
    try {
      await callAction("subscriptions.remove", { artist_id: artistId }, "取消订阅失败");
      subsMsg("已取消订阅 " + artistId, "ok");
      await loadSubscriptions();
    } catch (err) {
      subsMsg("取消订阅失败：" + (err && err.message ? err.message : String(err)), "err");
    }
  }

  // 通过宿主同源 postMessage 桥接逐首提交下载入库（/api/sources/import）
  var pendingImport = new Map();
  var importSeq = 0;
  window.addEventListener("message", function (ev) {
    var data = ev && ev.data;
    if (!data || data.type !== "yuki:import-track-result") return;
    var cb = pendingImport.get(String(data.requestId || ""));
    if (cb) { pendingImport.delete(String(data.requestId || "")); cb(data); }
  });

  function importOneTrack(track, timeoutMs) {
    return new Promise(function (resolve, reject) {
      importSeq += 1;
      var requestId = "hiro-sub-" + Date.now() + "-" + importSeq;
      var timer = setTimeout(function () {
        pendingImport.delete(requestId);
        reject(new Error("等待宿主响应超时"));
      }, timeoutMs || 30000);
      pendingImport.set(requestId, function (res) {
        clearTimeout(timer);
        resolve(res);
      });
      var payload = {
        title: track.title,
        artist: track.artist,
        artists: track.artists,
        album: track.album,
        duration_ms: track.duration_ms,
        cover_url: track.cover_url,
        platform: "apple_music",
        ref_id: track.ref_id,
        plugin_id: "hiro-apple-music",
        isrc: track.isrc,
      };
      window.parent.postMessage({ type: "yuki:import-track", requestId: requestId, track: payload }, window.location.origin);
    });
  }

  var IMPORT_BATCH_SIZE = 15;

  async function importPendingTracks() {
    var btn = $("subsImportBtn");
    var prog = $("subsProgress");
    if (!btn || btn.disabled) return;
    btn.disabled = true;
    try {
      // 取一批（默认 15 首，避免并发过高触发下载拥堵）逐首提交
      var listData = await callAction("subscriptions.tracks", { state: "pending", limit: IMPORT_BATCH_SIZE }, "读取待下载曲目失败");
      var list = Array.isArray(listData.items) ? listData.items : [];
      if (!list.length) { subsMsg("没有待下载的曲目。", "ok"); return; }
      var ok = 0, fail = 0, dup = 0, lastErr = "";
      for (var i = 0; i < list.length; i += 1) {
        var t = list[i];
        if (prog) prog.textContent = "提交中 " + (i + 1) + "/" + list.length + "…";
        try {
          var res = await importOneTrack(t);
          if (res && res.ok) {
            if (res.duplicate || res.skipped) dup += 1; else ok += 1;
            await callAction("subscriptions.mark", { ref_ids: [t.ref_id], state: "queued" });
          } else {
            fail += 1;
            lastErr = (res && (res.message || res.error)) || "宿主拒绝导入";
            await callAction("subscriptions.mark", { ref_ids: [t.ref_id], state: "failed" });
          }
        } catch (e) {
          fail += 1;
          lastErr = e && e.message ? e.message : String(e);
        }
      }
      if (prog) prog.textContent = "";
      var summary = "本轮提交完成：成功 " + ok + " 首，已存在跳过 " + dup + " 首，失败 " + fail + " 首。";
      if (fail && lastErr) summary += "（最近错误：" + lastErr + "）";
      else summary += "可再次点击继续下一批。";
      subsMsg(summary, fail ? "warn" : "ok");
      await loadSubscriptions();
    } catch (err) {
      if (prog) prog.textContent = "";
      subsMsg("提交失败：" + (err && err.message ? err.message : String(err)), "err");
    } finally {
      btn.disabled = false;
    }
  }

  if ($("subsSearchBtn")) $("subsSearchBtn").addEventListener("click", searchArtists);
  if ($("subsQuery")) $("subsQuery").addEventListener("keydown", function (ev) { if (ev.key === "Enter") searchArtists(); });
  if ($("subsAddBtn")) $("subsAddBtn").addEventListener("click", addSubscription);
  if ($("subsImportBtn")) $("subsImportBtn").addEventListener("click", importPendingTracks);
  if ($("subsRefreshBtn")) $("subsRefreshBtn").addEventListener("click", loadSubscriptions);
  if ($("subsCard")) loadSubscriptions();

  $("refreshBtn").addEventListener("click", loadHealth);
  loadHealth();
})();
