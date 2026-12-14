(() => {
  const demoDialog = document.getElementById('demoDialog');
  const demoForm = document.getElementById('demoForm');
  const demoFeedback = document.getElementById('demoFeedback');
  const feedbackPreview = document.getElementById('feedbackPreview');
  const toastEl = document.getElementById('toast');

  let toastTimer = null;

  function showToast(message) {
    if (!toastEl) return;
    toastEl.textContent = message;
    toastEl.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      toastEl.hidden = true;
    }, 2600);
  }

  async function copyText(text, successMsg) {
    try {
      await navigator.clipboard.writeText(text);
      showToast(successMsg);
    } catch {
      showToast('请手动复制内容');
    }
  }

  function resetDialogState() {
    if (demoForm) {
      demoForm.hidden = false;
      demoForm.reset();
    }
    if (demoFeedback) {
      demoFeedback.hidden = true;
    }
  }

  document.querySelectorAll('[data-open-demo]').forEach((btn) => {
    btn.addEventListener('click', () => {
      resetDialogState();
      demoDialog?.showModal();
    });
  });

  document.getElementById('closeDialogBtn')?.addEventListener('click', () => demoDialog?.close());
  document.getElementById('cancelDialogBtn')?.addEventListener('click', () => demoDialog?.close());
  document.getElementById('doneDialogBtn')?.addEventListener('click', () => demoDialog?.close());

  if (demoDialog && !('closedBy' in HTMLDialogElement.prototype)) {
    demoDialog.addEventListener('click', (event) => {
      if (event.target !== demoDialog) return;
      const rect = demoDialog.getBoundingClientRect();
      const inside =
        rect.top <= event.clientY &&
        event.clientY <= rect.top + rect.height &&
        rect.left <= event.clientX &&
        event.clientX <= rect.left + rect.width;
      if (!inside) demoDialog.close();
    });
  }

  const submitLeadBtn = document.getElementById('submitLeadBtn');
  const feedbackTitle = document.getElementById('feedbackTitle');

  demoForm?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const formData = new FormData(demoForm);
    const org = String(formData.get('org') || '').trim();
    const contact = String(formData.get('contact') || '').trim();
    const note = String(formData.get('note') || '').trim();
    const sourceHost = window.location.hostname || 'hetu.xinhong.tech';

    if (submitLeadBtn) {
      submitLeadBtn.disabled = true;
      submitLeadBtn.textContent = '提交中...';
    }

    try {
      const resp = await fetch('/api/v2/portal/leads', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          org_name: org,
          contact,
          note,
          source_host: sourceHost,
        }),
      });

      if (!resp.ok) {
        let errMsg = `提交失败（HTTP ${resp.status}）`;
        try {
          const errJson = await resp.json();
          if (errJson?.detail) errMsg = String(errJson.detail);
        } catch {
          // ignore non-json body
        }
        throw new Error(errMsg);
      }

      const saved = await resp.json();
      if (feedbackTitle) {
        feedbackTitle.textContent = `✓ 预约已提交入库（编号 #${saved.id}），技术团队将尽快联系您`;
      }
      if (feedbackPreview) {
        feedbackPreview.textContent = [
          `预约编号：#${saved.id}`,
          `企业/环保站：${saved.org_name}`,
          `联系方式：${saved.contact}`,
          saved.note ? `补充需求：${saved.note}` : null,
          '状态：已登记入库（待对接）',
        ]
          .filter(Boolean)
          .join('\n');
      }
      demoForm.hidden = true;
      if (demoFeedback) demoFeedback.hidden = false;
      showToast(`预约已入库（#${saved.id}）`);
    } catch (err) {
      const msg = err instanceof Error ? err.message : '网络异常，请稍后重试';
      showToast(msg);
    } finally {
      if (submitLeadBtn) {
        submitLeadBtn.disabled = false;
        submitLeadBtn.textContent = '提交预约';
      }
    }
  });

  document.getElementById('copySummaryBtn')?.addEventListener('click', () => {
    const text = feedbackPreview?.textContent || '';
    if (text) copyText(text, '已复制预约摘要，可直接发送给新宏科技对接人');
  });

  document.getElementById('copyDomainBtn')?.addEventListener('click', () => {
    copyText('https://hetu.xinhong.tech', '已复制官网地址 https://hetu.xinhong.tech');
  });

  // ============================================================
  // 1. Hero 活体客户端左侧导航切换 + 实时数值微跳动
  // ============================================================
  const railBtns = Array.from(document.querySelectorAll('[data-app-tab]'));
  const appPanes = Array.from(document.querySelectorAll('[data-app-pane]'));

  function switchAppTab(tabName) {
    railBtns.forEach((b) => b.classList.toggle('is-active', b.dataset.appTab === tabName));
    appPanes.forEach((p) => p.classList.toggle('is-active', p.dataset.appPane === tabName));
  }

  railBtns.forEach((btn) => {
    btn.addEventListener('click', () => switchAppTab(btn.dataset.appTab));
  });

  // 模拟 5 秒热轮询细微跳动
  const codEl = document.querySelector('[data-live-cod]');
  const nh3El = document.querySelector('[data-live-nh3]');
  const doEl = document.querySelector('[data-live-do]');
  const flowEl = document.querySelector('[data-live-flow]');
  let tick = 0;
  setInterval(() => {
    tick += 1;
    const delta = Math.sin(tick * 0.9);
    if (codEl) codEl.innerHTML = `${(142.6 + delta * 1.4).toFixed(1)} <small>mg/L</small>`;
    if (nh3El) nh3El.innerHTML = `${(46.8 + delta * 0.5).toFixed(1)} <small>mg/L</small>`;
    if (doEl) doEl.innerHTML = `${(2.65 + delta * 0.08).toFixed(2)} <small>mg/L</small>`;
    if (flowEl) flowEl.innerHTML = `${(286.4 + tick * 0.3).toFixed(1)} <small>m³</small>`;
  }, 5000);

  // ============================================================
  // 2. Hero 右侧「河图 AI 运营助手」真实场景交互
  // ============================================================
  const AGENT_SCENARIOS = {
    nh3: {
      user: '为什么今天早上出水氨氮涨到 46.8 mg/L 了？该怎么调？',
      tools: ['✓ get_live_values(614点)', '✓ get_active_alerts()', '✓ search_kb("养殖污水氨氮")'],
      html: `
        <p><strong>诊断结论：</strong>06:30–08:10 猪舍清粪带来进水负荷骤增（+18%），好氧池溶解氧从 3.1 降至 <strong>2.65 mg/L</strong>，硝化反应略显不足。</p>
        <ul>
          <li>建议将 <strong>1# 罗茨风机</strong> 频率从 42.5 Hz 上调至 <strong>45.0 Hz</strong>（维持 DO 3.0–3.2 mg/L）；</li>
          <li>核查碳源加药罐（当前余量仅 <strong>24%</strong>），建议中午前补液。</li>
        </ul>
      `,
      targetTab: 'scada',
    },
    card: {
      user: '帮我在总览页生成一张「曝气能耗与氨氮相关性」监控卡片',
      tools: ['✓ list_variables("风机,DO,氨氮")', '✓ get_current_cards()', '✓ apply_draft_cards(1)'],
      html: `
        <p><strong>已为您生成看板草稿卡片：</strong>自动匹配 <code>1#罗茨风机频率</code>、<code>好氧池DO</code> 与 <code>出水氨氮</code> 三个测点，已按 2 列宽写入左侧「总览」面板。</p>
        <ul>
          <li>自动设定安全量程：DO 1.5–4.0 mg/L，氨氮预警线 50 mg/L；</li>
          <li>已自动切换至「总览」视图预览效果。</li>
        </ul>
      `,
      targetTab: 'dashboard',
      applyDraft: true,
    },
    blower: {
      user: '排查一下 1# 罗茨风机电流和站内加药泵运行有没有异常？',
      tools: ['✓ get_live_values("风机,加药")', '✓ get_ledger_summary(7d)'],
      html: `
        <p><strong>巡检结果：</strong>1# 罗茨风机电流 <strong>28.4 A</strong>（额定 35 A，运行平稳无堵转）；PAC 混凝加药泵正常。</p>
        <ul>
          <li><strong>唯一注意项：</strong>碳源加药罐液位降至 <strong>0.48 m (24%)</strong>，按近 7 日台账日耗量估算还可维持约 14 小时，建议安排补药。</li>
        </ul>
      `,
      targetTab: 'scada',
    },
  };

  const promptChips = Array.from(document.querySelectorAll('[data-agent-scenario]'));
  const agentUserMsg = document.getElementById('agentUserMsg');
  const agentToolsBox = document.getElementById('agentToolsBox');
  const agentAiMsg = document.getElementById('agentAiMsg');
  const aiDraftCardSlot = document.getElementById('aiDraftCardSlot');

  function bindAgentMsgButtons() {
    document.getElementById('agentCopyBtn')?.addEventListener('click', () => {
      const txt = agentAiMsg?.innerText.replace(/复制\s*引用追问/, '').trim() || '';
      copyText(txt, '已复制 AI 诊断结论');
    });
    document.getElementById('agentQuoteBtn')?.addEventListener('click', () => {
      showToast('已引用该条诊断结论到追问输入框（客户端原生能力）');
    });
  }
  bindAgentMsgButtons();

  promptChips.forEach((chip) => {
    chip.addEventListener('click', () => {
      const key = chip.dataset.agentScenario;
      const sc = AGENT_SCENARIOS[key];
      if (!sc) return;

      promptChips.forEach((c) => c.classList.toggle('is-active', c === chip));
      if (agentUserMsg) agentUserMsg.textContent = sc.user;
      if (agentToolsBox) {
        agentToolsBox.innerHTML = sc.tools.map((t) => `<span class="tool-pill">${t}</span>`).join('');
      }
      if (agentAiMsg) {
        agentAiMsg.innerHTML = `${sc.html}
          <div class="agent-msg-actions">
            <button type="button" class="mini-act" id="agentCopyBtn">复制</button>
            <button type="button" class="mini-act" id="agentQuoteBtn">引用追问</button>
          </div>`;
        bindAgentMsgButtons();
      }
      if (sc.targetTab) switchAppTab(sc.targetTab);
      if (sc.applyDraft && aiDraftCardSlot) {
        aiDraftCardSlot.innerHTML = `
          <div class="dash-card-top"><span>✓ 已应用 · 曝气能耗与氨氮相关性</span><span class="isa-badge isa-ok">AI 卡片已上线</span></div>
          <p class="dash-card-note">联动测点：1# 罗茨风机 (42.5Hz / 28.4A) ↔ 好氧池 DO (2.65 mg/L) ↔ 出水氨氮 (46.8 mg/L)</p>
        `;
      }
    });
  });

  // ============================================================
  // 3. 365 天交互曲线时间跨度切换
  // ============================================================
  const RANGE_DATA = {
    '24h': {
      desc: '近 24 小时 · 识别早晚清粪负荷波峰',
      cod: 'M36 135 C120 125, 190 78, 270 84 C360 90, 440 120, 520 96 C570 84, 600 102, 620 98',
      nh3: 'M36 156 C120 150, 190 112, 270 118 C360 124, 440 144, 520 126 C570 118, 600 132, 620 128',
    },
    '7d': {
      desc: '近 7 天 · 周度水质稳定达标趋势与加药波动',
      cod: 'M36 122 C130 108, 220 116, 310 92 C410 72, 490 104, 620 88',
      nh3: 'M36 148 C130 142, 220 146, 310 128 C410 114, 490 134, 620 122',
    },
    '30d': {
      desc: '近 30 天 · 月度生化池脱氮效率与环保迎检报表',
      cod: 'M36 110 C150 96, 260 124, 380 102 C490 82, 560 94, 620 82',
      nh3: 'M36 142 C150 134, 260 152, 380 136 C490 120, 560 126, 620 116',
    },
    '365d': {
      desc: '近 365 天 · 全年冬夏水温变化与 Prometheus 热存全量回溯',
      cod: 'M36 92 C140 76, 260 118, 390 132 C500 116, 565 88, 620 96',
      nh3: 'M36 122 C140 108, 260 144, 390 154 C500 140, 565 118, 620 124',
    },
  };

  const rangeBtns = Array.from(document.querySelectorAll('[data-range]'));
  const rangeDesc = document.getElementById('rangeDesc');
  const codLinePath = document.getElementById('codLinePath');
  const codAreaPath = document.getElementById('codAreaPath');
  const nh3LinePath = document.getElementById('nh3LinePath');

  rangeBtns.forEach((btn) => {
    btn.addEventListener('click', () => {
      const cfg = RANGE_DATA[btn.dataset.range];
      if (!cfg) return;
      rangeBtns.forEach((b) => b.classList.toggle('is-active', b === btn));
      if (rangeDesc) rangeDesc.textContent = cfg.desc;
      if (codLinePath) codLinePath.setAttribute('d', cfg.cod);
      if (codAreaPath) codAreaPath.setAttribute('d', `${cfg.cod} L620 180 L36 180 Z`);
      if (nh3LinePath) nh3LinePath.setAttribute('d', cfg.nh3);
    });
  });

  // ============================================================
  // 4. DWG 图纸 + PLC 点表 → AI 一键生成实时 SCADA 组态交互工作台
  // ============================================================
  const dwgWorkbench = document.getElementById('dwgWorkbench');
  const runDwgBtn = document.getElementById('runDwgConvertBtn');
  const wbSteps = Array.from(document.querySelectorAll('[data-wb-step]'));
  const wbOutputStatus = document.getElementById('wbOutputStatus');
  const wbHzBtns = Array.from(document.querySelectorAll('[data-set-hz]'));
  const wbBlowerHz = document.getElementById('wbBlowerHz');
  const wbBlowerState = document.getElementById('wbBlowerState');
  const wbDoVal = document.getElementById('wbDoVal');

  let convertRunning = false;

  runDwgBtn?.addEventListener('click', () => {
    if (convertRunning || !dwgWorkbench) return;
    convertRunning = true;
    dwgWorkbench.dataset.state = 'converting';
    runDwgBtn.disabled = true;
    runDwgBtn.textContent = 'AI 生成中...';
    if (wbOutputStatus) wbOutputStatus.textContent = '● AI 正在解析图纸与点表...';

    wbSteps.forEach((s) => s.classList.remove('is-done', 'is-active'));

    setTimeout(() => {
      wbSteps[0]?.classList.add('is-active');
    }, 100);
    setTimeout(() => {
      wbSteps[0]?.classList.replace('is-active', 'is-done');
      wbSteps[1]?.classList.add('is-active');
    }, 650);
    setTimeout(() => {
      wbSteps[1]?.classList.replace('is-active', 'is-done');
      wbSteps[2]?.classList.add('is-active');
    }, 1250);
    setTimeout(() => {
      wbSteps[2]?.classList.replace('is-active', 'is-done');
      dwgWorkbench.dataset.state = 'ready';
      runDwgBtn.disabled = false;
      runDwgBtn.textContent = '重新演练生成过程';
      if (wbOutputStatus) wbOutputStatus.textContent = '● 实时运行中（可点击控风机）';
      convertRunning = false;
      showToast('AI 已完成 DWG 识图与 614 个点位自动绑定，组态已上线');
    }, 1850);
  });

  const wbRotorL = document.getElementById('wbRotorL');
  const wbRotorR = document.getElementById('wbRotorR');
  const wbBubbles = document.getElementById('wbBubbles');
  const wbAirFlow = document.getElementById('wbAirFlow');

  wbHzBtns.forEach((btn) => {
    btn.addEventListener('click', () => {
      const hz = btn.dataset.setHz || '42.5';
      const doVal = btn.dataset.setDo || '2.65';
      const stopped = hz === '0.0';
      wbHzBtns.forEach((b) => b.classList.toggle('is-active', b === btn));
      if (wbBlowerHz) wbBlowerHz.textContent = `${hz} Hz`;
      if (wbDoVal) wbDoVal.textContent = `${doVal} mg/L`;
      if (wbBlowerState) {
        wbBlowerState.textContent = stopped ? '○ 1#风机已停机' : '● 1#风机运行';
        wbBlowerState.setAttribute('fill', stopped ? '#94a3b8' : '#34d399');
      }
      // 真实联动原厂三叶罗茨风机转子、曝气气流与微孔气泡启停！
      [wbRotorL, wbRotorR, wbAirFlow].forEach((el) => el?.classList.toggle('is-paused', stopped));
      if (wbBubbles) wbBubbles.style.opacity = stopped ? '0' : '1';
    });
  });

  // IntersectionObserver fallback for browsers without native CSS scroll-driven animations
  if (
    !CSS.supports('(animation-timeline: view()) and (animation-range: entry)') &&
    window.matchMedia('(prefers-reduced-motion: no-preference)').matches
  ) {
    const items = document.querySelectorAll('.reveal-item');
    items.forEach((el) => el.classList.add('reveal-fallback-hidden'));

    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) {
            entry.target.classList.add('reveal-fallback-visible');
            observer.unobserve(entry.target);
          }
        }
      },
      { threshold: 0.12 }
    );

    items.forEach((el) => observer.observe(el));
  }
})();
