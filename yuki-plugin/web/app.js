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
    subsState.artists = Array.isArray(items) ? items : [];
    if (!items || !items.length) {
      box.appendChild(make("div", "empty", "还没有订阅歌手。搜索并订阅一个歌手开始。"));
      return;
    }
    items.forEach(function (it) {
      var row = make("div", "subs-row");
      var parts = [
        (it.name || it.artist_id),
        "共 " + (it.total || 0) + " 首",
        "待下载 " + (it.pending || 0)
      ];
      if (it.queued) parts.push("已提交 " + it.queued);
      parts.push("已入库 " + (it.imported || 0));
      if (it.skipped) parts.push("已过滤 " + it.skipped);
      row.appendChild(make("span", "grow", parts.join(" · ")));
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

  function normKey(text) {
    return String(text || "")
      .replace(/（/g, "(")
      .replace(/）/g, ")")
      .replace(/【/g, "[")
      .replace(/】/g, "]")
      .trim()
      .toLowerCase()
      .replace(/\s+/g, " ");
  }

  async function fetchLibraryTitlesForArtist(artistName) {
    var q = encodeURIComponent(String(artistName || "").trim());
    if (!q) return null;
    var titles = new Set();
    var pageSize = 200;
    var offset = 0;
    var maxPages = 25;
    for (var page = 0; page < maxPages; page += 1) {
      var url = "/api/library/recordings?q=" + q + "&limit=" + pageSize + "&offset=" + offset;
      try {
        var resp = await fetch(url, {
          method: "GET",
          credentials: "same-origin",
          headers: { "Accept": "application/json" },
        });
        if (!resp || !resp.ok) return page === 0 ? null : titles;
        var body = await resp.json();
        var recs = Array.isArray(body && body.items)
          ? body.items
          : (Array.isArray(body && body.recordings) ? body.recordings : null);
        if (!recs) return page === 0 ? null : titles;
        recs.forEach(function (r) {
          if (r && r.title) titles.add(normKey(r.title));
        });
        offset += recs.length;
        var total = Number((body && body.total) || 0);
        if (!recs.length || recs.length < pageSize || (total > 0 && offset >= total)) {
          break;
        }
      } catch (_) {
        return page === 0 ? null : titles;
      }
    }
    return titles;
  }

  async function reconcileImported(opts) {
    var silent = Boolean(opts && opts.silent);
    var artists = subsState.artists || [];
    if (!artists.length) {
      if (!silent) subsMsg("当前没有已订阅歌手。", "warn");
      return { updated: 0, supported: true };
    }
    var updated = 0;
    var anyOk = false;
    for (var i = 0; i < artists.length; i += 1) {
      var sub = artists[i];
      if (!sub || (!sub.queued && !sub.pending)) continue;
      var libTitles = await fetchLibraryTitlesForArtist(sub.name);
      if (!libTitles) continue;
      anyOk = true;
      var matchedRefs = [];
      var statesToCheck = ["queued", "pending"];
      for (var s = 0; s < statesToCheck.length; s += 1) {
        var td = await callAction("subscriptions.tracks", {
          artist_id: sub.artist_id,
          state: statesToCheck[s],
          limit: 1000,
        }, "读取曲目列表失败");
        var list = Array.isArray(td.items) ? td.items : [];
        for (var j = 0; j < list.length; j += 1) {
          var tr = list[j];
          if (tr && tr.ref_id && libTitles.has(normKey(tr.title))) {
            matchedRefs.push(tr.ref_id);
          }
        }
      }
      if (matchedRefs.length) {
        await callAction("subscriptions.mark", { ref_ids: matchedRefs, state: "imported" }, "更新入库状态失败");
        updated += matchedRefs.length;
      }
    }
    if (updated > 0) {
      await loadSubscriptions({ skipReconcile: true });
    }
    if (!silent) {
      if (!anyOk) {
        subsMsg("当前页面环境无法直接读取曲库接口，将在提交时自动按宿主去重结果同步「已入库」状态。", "warn");
      } else if (updated > 0) {
        subsMsg("对账完成：已将 " + updated + " 首曲库中已有歌曲更新为「已入库」。", "ok");
      } else {
        subsMsg("对账完成：所有已入库曲目状态已是最新。", "ok");
      }
    }
    return { updated: updated, supported: anyOk };
  }

  var initialReconcileDone = false;

  async function loadSubscriptions(opts) {
    try {
      var d = await callAction("subscriptions.list", {}, "读取订阅失败");
      var items = Array.isArray(d.items) ? d.items : [];
      renderSubsList(items);
      var badge = $("subsBadge");
      if (badge) badge.textContent = "已订阅 " + items.length + " 位歌手";
      if (!initialReconcileDone && !(opts && opts.skipReconcile) && items.some(function (x) { return (x.queued || 0) > 0; })) {
        initialReconcileDone = true;
        reconcileImported({ silent: true });
      }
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
        include_singles: Boolean($("subsSingles") ? $("subsSingles").checked : true),
        skip_soundtracks: Boolean($("subsSkipOst") ? $("subsSkipOst").checked : true),
        artist_match_only: Boolean($("subsArtistOnly") ? $("subsArtistOnly").checked : true),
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
  var SERVER_BATCH_CHUNK_SIZE = 100;
  var AUTO_BATCH_COOLDOWN_SECS = 20;
  var importRunning = false;
  var autoStopRequested = false;

  function setImportButtonsState(mode) {
    var singleBtn = $("subsImportBtn");
    var autoBtn = $("subsAutoImportBtn");
    var recBtn = $("subsReconcileBtn");
    if (mode === "single") {
      if (singleBtn) singleBtn.disabled = true;
      if (autoBtn) autoBtn.disabled = true;
      if (recBtn) recBtn.disabled = true;
    } else if (mode === "server_batch") {
      if (singleBtn) singleBtn.disabled = true;
      if (autoBtn) {
        autoBtn.disabled = true;
        autoBtn.textContent = "正在交给 Yuki 后台队列…";
      }
      if (recBtn) recBtn.disabled = true;
    } else if (mode === "auto") {
      if (singleBtn) singleBtn.disabled = true;
      if (autoBtn) {
        autoBtn.disabled = false;
        autoBtn.textContent = "暂停自动提交";
      }
      if (recBtn) recBtn.disabled = true;
    } else {
      if (singleBtn) singleBtn.disabled = false;
      if (autoBtn) {
        autoBtn.disabled = false;
        autoBtn.textContent = "全部后台入队（可切页/关浏览器）";
      }
      if (recBtn) recBtn.disabled = false;
    }
  }

  function buildBatchImportItem(track) {
    var item = {
      plugin_id: "hiro-apple-music",
      ref_id: track.ref_id,
      title: track.title || undefined,
      artist: track.artist || undefined,
      artists: Array.isArray(track.artists) && track.artists.length ? track.artists : undefined,
      album: track.album || undefined,
      platform: "apple_music",
      duration_ms: typeof track.duration_ms === "number" && track.duration_ms > 0 ? track.duration_ms : undefined,
      cover_url: track.cover_url || undefined,
      isrc: track.isrc || undefined,
    };
    if (typeof track.duration_ms === "number" && track.duration_ms >= 1000) {
      item.expected_duration_secs = Math.round(track.duration_ms / 1000);
    }
    return item;
  }

  async function tryServerBatchEnqueueAll() {
    var prog = $("subsProgress");
    var listData = await callAction("subscriptions.tracks", { state: "pending", limit: 1000 }, "读取待下载曲目失败");
    var list = Array.isArray(listData.items) ? listData.items : [];
    if (!list.length) {
      return { supported: true, empty: true, total: 0, queued: 0, skipped: 0, failed: 0, batchesCount: 0, delayedCount: 0 };
    }
    var totalQueued = 0, totalSkipped = 0, totalFailed = 0, totalBatches = 0, totalDelayed = 0;
    var chunks = [];
    for (var i = 0; i < list.length; i += SERVER_BATCH_CHUNK_SIZE) {
      chunks.push(list.slice(i, i + SERVER_BATCH_CHUNK_SIZE));
    }
    for (var c = 0; c < chunks.length; c += 1) {
      var chunk = chunks[c];
      if (prog) {
        prog.textContent = "正在交给 Yuki 后台队列（第 " + (c + 1) + "/" + chunks.length + " 批，共 " + list.length + " 首）…";
      }
      var resp;
      try {
        resp = await fetch("/api/sources/import/batch", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json", "Accept": "application/json" },
          body: JSON.stringify({ items: chunk.map(buildBatchImportItem) }),
        });
      } catch (_) {
        if (c === 0) return { supported: false };
        break;
      }
      if (!resp || !resp.ok) {
        // First chunk rejected (e.g. auth/endpoint unavailable) -> seamlessly fall back to postMessage loop.
        if (c === 0) return { supported: false, status: resp ? resp.status : 0 };
        break;
      }
      var body = {};
      try { body = await resp.json(); } catch (_) { body = {}; }
      if (body && body.ok === false) {
        if (c === 0) return { supported: false, message: (body.error && body.error.message) || body.message || "" };
        break;
      }
      var jobIds = Array.isArray(body && body.job_ids)
        ? body.job_ids
        : (Array.isArray(body && body.jobs) ? body.jobs.map(function (j) { return j && j.job_id; }).filter(Boolean) : []);
      var queued = Number((body && typeof body.queued === "number" ? body.queued : jobIds.length) || 0);
      var skipped = Number((body && body.skipped) || 0);
      var failed = Number((body && body.failed) || 0);
      totalQueued += queued;
      totalSkipped += skipped;
      totalFailed += failed;
      totalBatches += Number((body && body.batches_count) || 1);
      totalDelayed += Number((body && body.scheduled_delayed_count) || 0);

      // Mark tracks in local subscription DB based on per-item results if provided, else chunk summary.
      var perItem = Array.isArray(body && body.results) ? body.results : (Array.isArray(body && body.items) ? body.items : null);
      if (perItem && perItem.length === chunk.length) {
        var impRefs = [], qRefs = [], failRefs = [];
        for (var k = 0; k < chunk.length; k += 1) {
          var rItem = perItem[k] || {};
          var refId = chunk[k].ref_id;
          if (rItem.skipped || rItem.duplicate || rItem.status === "skipped") impRefs.push(refId);
          else if (rItem.ok === false || rItem.error || rItem.status === "failed") failRefs.push(refId);
          else qRefs.push(refId);
        }
        if (impRefs.length) await callAction("subscriptions.mark", { ref_ids: impRefs, state: "imported" });
        if (qRefs.length) await callAction("subscriptions.mark", { ref_ids: qRefs, state: "queued" });
        if (failRefs.length) await callAction("subscriptions.mark", { ref_ids: failRefs, state: "failed" });
      } else {
        var chunkRefs = chunk.map(function (t) { return t.ref_id; });
        if (failed > 0 && queued === 0 && skipped === 0) {
          await callAction("subscriptions.mark", { ref_ids: chunkRefs, state: "failed" });
        } else if (queued === 0 && skipped > 0 && failed === 0) {
          await callAction("subscriptions.mark", { ref_ids: chunkRefs, state: "imported" });
        } else {
          await callAction("subscriptions.mark", { ref_ids: chunkRefs, state: "queued" });
        }
      }
    }
    return {
      supported: true,
      empty: false,
      total: list.length,
      queued: totalQueued,
      skipped: totalSkipped,
      failed: totalFailed,
      batchesCount: totalBatches,
      delayedCount: totalDelayed,
    };
  }

  function sleepInterruptible(secs, onTick) {
    return new Promise(function (resolve) {
      var endAt = Date.now() + secs * 1000;
      function step() {
        if (autoStopRequested) { resolve(false); return; }
        var left = Math.ceil((endAt - Date.now()) / 1000);
        if (left <= 0) { resolve(true); return; }
        if (onTick) onTick(left);
        setTimeout(step, 250);
      }
      step();
    });
  }

  async function runOneImportBatch(opts) {
    var prog = $("subsProgress");
    var attempted = (opts && opts.attempted) || null;
    var prefix = (opts && opts.prefix) || "";
    var listData = await callAction("subscriptions.tracks", { state: "pending", limit: IMPORT_BATCH_SIZE }, "读取待下载曲目失败");
    var rawList = Array.isArray(listData.items) ? listData.items : [];
    var list = attempted ? rawList.filter(function (t) { return t && !attempted.has(t.ref_id); }) : rawList;
    if (!list.length) {
      return { total: 0, ok: 0, dup: 0, fail: 0, lastErr: "", stopped: false };
    }
    var ok = 0, fail = 0, dup = 0, lastErr = "", stopped = false;
    for (var i = 0; i < list.length; i += 1) {
      if (opts && opts.interruptible && autoStopRequested) {
        stopped = true;
        break;
      }
      var t = list[i];
      if (attempted) attempted.add(t.ref_id);
      if (prog) prog.textContent = prefix + "提交中 " + (i + 1) + "/" + list.length + "（" + (t.title || "") + "）…";
      try {
        var res = await importOneTrack(t);
        if (res && res.ok) {
          if (res.duplicate || res.skipped) {
            dup += 1;
            await callAction("subscriptions.mark", { ref_ids: [t.ref_id], state: "imported" });
          } else {
            ok += 1;
            await callAction("subscriptions.mark", { ref_ids: [t.ref_id], state: "queued" });
          }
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
    return { total: list.length, ok: ok, dup: dup, fail: fail, lastErr: lastErr, stopped: stopped };
  }

  async function importPendingTracks() {
    var prog = $("subsProgress");
    if (importRunning) return;
    importRunning = true;
    autoStopRequested = false;
    setImportButtonsState("single");
    try {
      var r = await runOneImportBatch({ interruptible: false });
      if (prog) prog.textContent = "";
      if (!r.total) {
        subsMsg("没有待下载的曲目。", "ok");
        return;
      }
      var summary = "本批提交完成：新提交 " + r.ok + " 首，已在曲库 " + r.dup + " 首，失败 " + r.fail + " 首。";
      if (r.fail && r.lastErr) summary += "（最近错误：" + r.lastErr + "）";
      else summary += "可点「全部后台入队」一次性交给 Yuki 后台下载。";
      subsMsg(summary, r.fail ? "warn" : "ok");
      await loadSubscriptions({ skipReconcile: true });
    } catch (err) {
      if (prog) prog.textContent = "";
      subsMsg("提交失败：" + (err && err.message ? err.message : String(err)), "err");
    } finally {
      importRunning = false;
      setImportButtonsState("idle");
    }
  }

  async function autoImportAllTracks() {
    var prog = $("subsProgress");
    if (importRunning) {
      autoStopRequested = true;
      if (prog) prog.textContent = "正在暂停，当前曲目完成后立即停止…";
      return;
    }
    importRunning = true;
    autoStopRequested = false;
    setImportButtonsState("server_batch");
    try {
      // 优先走 Yuki 原生后台持久化批量入队（/api/sources/import/batch）：
      // 几秒内全部写入群晖 Yuki 后台队列，自带防风控限流与延迟调度，切页面或关闭浏览器也不中断。
      var batchRes = await tryServerBatchEnqueueAll();
      if (batchRes && batchRes.supported) {
        if (prog) prog.textContent = "";
        if (batchRes.empty) {
          subsMsg("没有待下载的曲目。", "ok");
        } else {
          var msg = "全部后台入队完成！已交由群晖 Yuki 后台队列处理：入队 " + batchRes.queued + " 首";
          if (batchRes.skipped > 0) msg += "，曲库已有跳过 " + batchRes.skipped + " 首";
          if (batchRes.failed > 0) msg += "，失败 " + batchRes.failed + " 首";
          if (batchRes.batchesCount > 1) {
            msg += "（Yuki 后台自动分 " + batchRes.batchesCount + " 批" +
              (batchRes.delayedCount > 0 ? "，含 " + batchRes.delayedCount + " 首持久化延迟调度" : "") + "）";
          }
          msg += "。现在可放心切换页面或关闭浏览器，到「任务」页可随时查看下载进度。";
          subsMsg(msg, batchRes.failed ? "warn" : "ok");
          await loadSubscriptions({ skipReconcile: true });
          reconcileImported({ silent: true });
        }
        return;
      }

      // 降级兜底：若当前宿主环境不支持直接批量入队，自动回退到前端节流分批模式
      setImportButtonsState("auto");
      subsMsg("当前环境暂不支持服务端一键批量入队，已自动切换为前端分批模式（请保持本页打开，随时可暂停）…", "warn");
      var totalOk = 0, totalDup = 0, totalFail = 0, batches = 0, lastErr = "";
      var attempted = new Set();
      while (!autoStopRequested) {
        batches += 1;
        var r = await runOneImportBatch({
          interruptible: true,
          attempted: attempted,
          prefix: "第 " + batches + " 批 · ",
        });
        totalOk += r.ok;
        totalDup += r.dup;
        totalFail += r.fail;
        if (r.lastErr) lastErr = r.lastErr;
        await loadSubscriptions({ skipReconcile: true });
        if (!r.total) {
          if (prog) prog.textContent = "";
          subsMsg(
            "全部待下载曲目已处理完毕！累计新提交 " + totalOk + " 首，已在曲库 " + totalDup + " 首，失败 " + totalFail + " 首。",
            totalFail ? "warn" : "ok"
          );
          reconcileImported({ silent: true });
          return;
        }
        if (r.stopped || autoStopRequested) {
          if (prog) prog.textContent = "";
          subsMsg(
            "已暂停自动提交：累计新提交 " + totalOk + " 首，已在曲库 " + totalDup + " 首，失败 " + totalFail + " 首。随时可再次点击继续。",
            "warn"
          );
          return;
        }
        if (r.ok === 0 && r.dup === 0 && r.fail > 0) {
          if (prog) prog.textContent = "";
          subsMsg(
            "本批全部失败，已自动暂停以避免空转：累计新提交 " + totalOk + " 首，失败 " + totalFail + " 首" +
            (lastErr ? "（最近错误：" + lastErr + "）" : "") + "。",
            "err"
          );
          return;
        }
        subsMsg(
          "第 " + batches + " 批完成（累计新提交 " + totalOk + " · 已在库 " + totalDup + " · 失败 " + totalFail + "），准备继续下一批…",
          "ok"
        );
        var waitSecs = r.ok > 0 ? AUTO_BATCH_COOLDOWN_SECS : 1;
        var keptGoing = await sleepInterruptible(waitSecs, function (left) {
          if (prog) prog.textContent = "节流等待 " + left + "s 后自动提交下一批（随时可点暂停）…";
        });
        if (!keptGoing) {
          if (prog) prog.textContent = "";
          subsMsg(
            "已暂停自动提交：累计新提交 " + totalOk + " 首，已在曲库 " + totalDup + " 首，失败 " + totalFail + " 首。",
            "warn"
          );
          return;
        }
      }
    } catch (err) {
      if (prog) prog.textContent = "";
      subsMsg("后台入队中断：" + (err && err.message ? err.message : String(err)), "err");
    } finally {
      importRunning = false;
      autoStopRequested = false;
      setImportButtonsState("idle");
    }
  }

  if ($("subsSearchBtn")) $("subsSearchBtn").addEventListener("click", searchArtists);
  if ($("subsQuery")) $("subsQuery").addEventListener("keydown", function (ev) { if (ev.key === "Enter") searchArtists(); });
  if ($("subsAddBtn")) $("subsAddBtn").addEventListener("click", addSubscription);
  if ($("subsImportBtn")) $("subsImportBtn").addEventListener("click", importPendingTracks);
  if ($("subsAutoImportBtn")) $("subsAutoImportBtn").addEventListener("click", autoImportAllTracks);
  if ($("subsReconcileBtn")) $("subsReconcileBtn").addEventListener("click", function () { reconcileImported({ silent: false }); });
  if ($("subsRefreshBtn")) $("subsRefreshBtn").addEventListener("click", function () { loadSubscriptions({ skipReconcile: false }); });
  if ($("subsCard")) loadSubscriptions();

  $("refreshBtn").addEventListener("click", loadHealth);
  loadHealth();
})();
