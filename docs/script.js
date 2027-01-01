const metrics = {
  pnl: document.querySelector("#metric-pnl"),
  profitFactor: document.querySelector("#metric-profit-factor"),
  averageWin: document.querySelector("#metric-average-win"),
  winRate: document.querySelector("#metric-win-rate"),
  historicalRisk: document.querySelector("#metric-historical-risk"),
};

async function hydrateLiveData(bundledSnapshot) {
  const status = document.querySelector("#snapshot-status");
  let fallback = false;
  try {
    let data;
    try {
      const response = await fetch("data.json", {
        cache: "no-store",
        signal: AbortSignal.timeout(10000),
      });
      if (!response.ok) throw new Error("snapshot unavailable");
      data = await response.json();
    } catch (error) {
      data = await bundledSnapshot;
      if (!data) throw error;
      fallback = true;
    }
    const timestamp = Date.parse(data.generated_at);
    const age = Date.now() - timestamp;
    const stale =
      !Number.isFinite(timestamp) ||
      age > 30 * 60 * 1000 ||
      age < -5 * 60 * 1000;
    status.textContent = `${fallback ? "Snapshot refresh failed; bundled historical evidence. " : ""}${stale ? "STALE historical snapshot. " : "Historical snapshot. "}Generated ${Number.isFinite(timestamp) ? new Date(timestamp).toISOString() : "at an unknown time"}. Current trade settings are reported separately above.`;
    if (data.funnel) {
      for (const name of [
        "signals",
        "intents",
        "plans",
        "actions",
        "strategies",
      ]) {
        const value = data.funnel[name];
        document.querySelector(`#count-${name}`).textContent = Number.isFinite(
          value,
        )
          ? value.toLocaleString()
          : "Unknown";
      }
    }
    const outcomes = data.engineering?.intent_outcomes;
    if (outcomes) {
      const reasons = outcomes.failed_by_reason;
      const safetyStops =
        reasons.risk_budget_guard +
        (reasons.protection_range_guard ?? 0) +
        reasons.ownership_guard +
        reasons.minimum_order_guard;
      const otherErrors = reasons.exchange_or_other + reasons.uncategorized;
      document.querySelector("#routing-outcomes").textContent =
        `${outcomes.executed} executed · ${safetyStops} safety stops · ${reasons.stale_request} stale · ${otherErrors} other errors · ${outcomes.skipped} skipped`;
    }
    if (data.risk?.risk_per_trade_pct != null) {
      metrics.historicalRisk.querySelector("strong").textContent =
        `${data.risk.risk_per_trade_pct}%`;
      metrics.historicalRisk.querySelector("p").textContent =
        "Configuration at the historical snapshot time; see the current trade feed for new-plan settings.";
      metrics.historicalRisk.querySelector("footer").textContent =
        "Historical cohorts retain their original assignments.";
    }
    renderLongRiskExperiment(data.risk?.demo_long_experiment);
    renderDemoExitExperiment(data.risk?.demo_exit_experiment);
    renderLongParticipationExperiment(
      data.risk?.demo_long_participation_experiment,
    );
    renderStrategyPnl(data.strategy_pnl);
    renderSideCohorts(data.strategy_pnl?.by_side);
    renderFillFollowthrough(data.fill_followthrough);
    renderOperations(data);
    renderBenchmark(data);
  } catch (error) {
    status.textContent =
      "Historical analysis unavailable or incomplete. No health or performance inferred. Current trade evidence is loaded independently above.";
  }
}

function renderTradeHistory(data, refreshFailed = false) {
  let section = document.querySelector("#trade-history");
  if (!section) {
    section = document.createElement("section");
    section.id = "trade-history";
    section.className = "trade-history shell";
    document.querySelector("#scorecard").before(section);
  }
  const olderExpanded = section.querySelector("details")?.open ?? false;
  section.replaceChildren();
  const add = (tag, text, parent = section) => {
    const element = document.createElement(tag);
    element.textContent = text;
    parent.append(element);
    return element;
  };
  add("h2", "Current settings & reconciled strategy trades");
  const history = data?.trade_history;
  const status = add("p", tradeStatusText(data, refreshFailed));
  status.setAttribute("role", "status");
  const risk = data?.risk ?? {};
  const formatters = {};
  const number = (value, digits = 2) => {
    if (!Number.isFinite(value)) return "Unknown";
    if (!formatters[digits]) {
      formatters[digits] = new Intl.NumberFormat("en-US", {
        maximumFractionDigits: digits,
      });
    }
    return formatters[digits].format(value);
  };
  const settings = add("dl", "");
  settings.className = "trade-settings";
  const controlFraction = risk.long_exit_control_fraction;
  let longExitSplit = "Unknown";
  if (risk.exit_profile && risk.exit_profile !== "payoff_early_tight_trail_long_015") {
    longExitSplit = "Off for this profile";
  } else if (risk.exit_profile && Number.isFinite(controlFraction)) {
    longExitSplit = controlFraction === 0
      ? "Off"
      : `${number(controlFraction * 100)}% control (0.20R) · ${number((1 - controlFraction) * 100)}% treatment (0.15R)`;
  }
  for (const [label, value] of [
    [
      "Base risk · new plans",
      risk.risk_per_trade_pct == null
        ? "Unknown"
        : `${number(risk.risk_per_trade_pct)}%`,
    ],
    ["LONG risk multiplier", number(risk.long_risk_multiplier)],
    [
      "Momentum gate",
      risk.long_momentum_gate_enabled === true
        ? "On"
        : risk.long_momentum_gate_enabled === false
          ? "Off"
          : "Unknown",
    ],
    [
      "Participation skip",
      Number.isFinite(risk.long_participation_skip_fraction)
        ? `${number(risk.long_participation_skip_fraction * 100)}%`
        : "Unknown",
    ],
    [
      "Portfolio stop-risk cap",
      risk.portfolio_stop_risk_cap_usdt == null
        ? "Unknown"
        : `${number(risk.portfolio_stop_risk_cap_usdt)} USDT`,
    ],
    ["Base exit profile", risk.exit_profile ?? "Unknown"],
    ["LONG exit split", longExitSplit],
  ]) {
    const pair = add("div", "", settings);
    add("dt", label, pair);
    add("dd", value, pair);
  }
  add(
    "p",
    "Historical rows retain their frozen risk policy. Partial exits count as one whole trade only after complete reconciliation. PnL includes reconciled fees and funding.",
  );
  const channelAnalytics = data?.channel_analytics;
  if (channelAnalytics?.available && Array.isArray(channelAnalytics.rows)) {
    const channelSection = add("section", "", section);
    channelSection.setAttribute("aria-label", "Channel signal and profitability meta-analysis");
    add("h3", "Channel signal & profitability meta-analysis", channelSection);
    add(
      "p",
      "Current risk includes size-reconciled trades whose recorded risk matches the active risk percentage. Size reconciliation requires matching entry and closed quantities and zero open entry orders. Terminal certification also requires evidence of each entry order's final state.",
      channelSection,
    );
    const scroll = add("div", "", channelSection);
    scroll.className = "trade-table-scroll";
    scroll.tabIndex = 0;
    scroll.setAttribute("role", "region");
    scroll.setAttribute(
      "aria-label",
      "Channel signal pickup and profitability table",
    );
    const table = add("table", "", scroll);
    add(
      "caption",
      "Per-channel signal funnel and reconciled strategy performance",
      table,
    );
    const headRow = add("tr", "", add("thead", "", table));
    for (const col of [
      "Channel",
      "Posts (done / total)",
      "Signal posts (%)",
      "Signals picked up (exec / open)",
      "Skipped / Failed / Unresolved",
      "Actions (exec / total)",
      "Open positions",
      "Current risk (W / L · WR)",
      "Current risk Net PnL · R · PF",
      "Current risk Avg Win / Loss · USDT",
      "All-time size-reconciled (W / L · WR)",
      "All-time size-reconciled Net PnL · R · PF",
      "Terminal-certified (W / L · WR)",
      "LONG (trades · WR · PnL)",
      "SHORT (trades · WR · PnL)",
      "Terminal Net PnL · USDT",
      "Terminal Net R",
      "Terminal Expectancy · R",
      "Terminal PF",
    ]) {
      add("th", col, headRow).scope = "col";
    }
    const tbody = add("tbody", "", table);
    const signed = (value, digits = 2) =>
      Number.isFinite(value)
        ? `${value > 0 ? "+" : ""}${number(value, digits)}`
        : "—";
    const pct = (value) =>
      Number.isFinite(value) ? `${number(value, 2)}%` : "—";
    const sideCell = (count, wr, pnl) =>
      count
        ? `${count} · ${pct(wr)} · ${signed(pnl, 2)} USDT`
        : "0";
    const allRows = channelAnalytics.totals
      ? [
          ...channelAnalytics.rows,
          { channel: "All sources", ...channelAnalytics.totals },
        ]
      : channelAnalytics.rows;
    for (const ch of allRows) {
      const tr = add("tr", "", tbody);
      const reasons = ch.failed_by_reason;
      const breakdown = reasons
        ? [
            ["ownership", reasons.ownership_guard],
            ["risk budget", reasons.risk_budget_guard],
            ["mirror protection range", reasons.protection_range_guard],
            ["stale", reasons.stale_request],
            ["minimum order", reasons.minimum_order_guard],
            ["exchange / other", reasons.exchange_or_other],
            ["missing reason", reasons.uncategorized],
          ]
        : [
            ["ownership", ch.failed_ownership_guard],
            ["risk budget", ch.failed_risk_budget_guard],
            ["other", ch.failed_other],
          ];
      const reasonText = breakdown
        .filter(([, count]) => count > 0)
        .map(([label, count]) => `${count} ${label}`)
        .join(" · ");
      const failedDetail = `${ch.skipped_intents ?? 0} / ${ch.failed_intents ?? 0}${reasonText ? ` (${reasonText})` : ""}`;
      const unresolved = ch.unresolved_intents;
      const unresolvedDetail = unresolved
        ? `${unresolved.pending} pending · ${unresolved.executing} executing · ${unresolved.uncertain} uncertain`
        : "Unresolved breakdown unavailable";
      const curCount = ch.current_risk_trades ?? 0;
      const curWl = `${curCount} (${ch.current_risk_winning_trades ?? 0}W / ${ch.current_risk_losing_trades ?? 0}L · ${pct(ch.current_risk_win_rate_pct)})`;
      const curPnl = curCount
        ? `${signed(ch.current_risk_net_pnl_usdt, 2)} USDT · ${signed(ch.current_risk_net_r, 2)}R · ${Number.isFinite(ch.current_risk_profit_factor) ? `${number(ch.current_risk_profit_factor, 2)}×` : "—"}`
        : "—";
      const curAvgMag = curCount
        ? `${signed(ch.current_risk_avg_win_usdt, 2)} / ${signed(ch.current_risk_avg_loss_usdt, 2)} USDT`
        : "—";
      const sizeRecCount = ch.size_reconciled_trades ?? ch.completed_trades ?? 0;
      const sizeRecWl = `${sizeRecCount} (${ch.size_reconciled_winning_trades ?? ch.winning_trades ?? 0}W / ${ch.size_reconciled_losing_trades ?? ch.losing_trades ?? 0}L · ${pct(ch.size_reconciled_win_rate_pct ?? ch.win_rate_pct)})`;
      const sizeRecPnl = sizeRecCount
        ? `${signed(ch.size_reconciled_net_pnl_usdt ?? ch.net_pnl_usdt, 2)} USDT · ${signed(ch.size_reconciled_net_r ?? ch.net_r, 2)}R · ${Number.isFinite(ch.size_reconciled_profit_factor) ? `${number(ch.size_reconciled_profit_factor, 2)}×` : "—"}`
        : "—";
      for (const cell of [
        ch.channel,
        `${ch.completed_posts ?? ch.total_posts ?? 0} / ${ch.total_posts ?? 0}`,
        `${ch.signal_posts ?? 0} (${pct(ch.signal_post_ratio_pct)})`,
        `${ch.executed_intents ?? 0} / ${ch.open_intents ?? 0} (${pct(ch.pickup_rate_pct)})`,
        `${failedDetail} · ${unresolvedDetail}`,
        `${ch.executed_actions ?? 0} / ${ch.lifecycle_actions ?? 0}`,
        `${ch.active_open_strategies ?? 0}`,
        curWl,
        curPnl,
        curAvgMag,
        sizeRecWl,
        sizeRecPnl,
        `${ch.completed_trades ?? 0} (${ch.winning_trades ?? 0}W / ${ch.losing_trades ?? 0}L · ${pct(ch.win_rate_pct)})`,
        sideCell(ch.long_trades, ch.long_win_rate_pct, ch.long_net_pnl_usdt),
        sideCell(ch.short_trades, ch.short_win_rate_pct, ch.short_net_pnl_usdt),
        signed(ch.net_pnl_usdt, 2),
        signed(ch.net_r, 3),
        signed(ch.expectancy_r, 3),
        Number.isFinite(ch.profit_factor) ? `${number(ch.profit_factor, 2)}×` : "—",
      ]) {
        add("td", cell, tr);
      }
    }
    if (Array.isArray(channelAnalytics.exit_cohorts) && channelAnalytics.exit_cohorts.length) {
      add("h3", "Exit profile & LONG A/B arm meta-analysis", channelSection);
      add(
        "p",
        "The LONG exit review counts terminal-certified trades at the current risk in each arm. The target is shown beside each count.",
        channelSection,
      );
      const exitScroll = add("div", "", channelSection);
      exitScroll.className = "trade-table-scroll";
      exitScroll.tabIndex = 0;
      exitScroll.setAttribute("role", "region");
      exitScroll.setAttribute("aria-label", "Exit profile meta-analysis table");
      const exitTable = add("table", "", exitScroll);
      add("caption", "Per-exit-profile strategy performance", exitTable);
      const exitHead = add("tr", "", add("thead", "", exitTable));
      for (const col of [
        "Exit profile",
        "LONG exit review · trades / target · net PnL",
        "Current risk (W / L · WR)",
        "Current risk Net PnL · R · PF",
        "Current risk Avg Win / Loss · USDT",
        "All-time size-reconciled (W / L · WR)",
        "All-time size-reconciled Net PnL · R · PF",
        "Terminal-certified (W / L · WR)",
        "Terminal Net PnL · USDT",
      ]) {
        add("th", col, exitHead).scope = "col";
      }
      const exitBody = add("tbody", "", exitTable);
      for (const ex of channelAnalytics.exit_cohorts) {
        const tr = add("tr", "", exitBody);
        const curN = ex.current_risk_trades ?? 0;
        const sizeN = ex.size_reconciled_trades ?? 0;
        const review = ex.current_risk_terminal;
        for (const cell of [
          ex.exit_profile,
          review
            ? `${review.trades} / ${review.review_target} · ${signed(review.net_pnl_usdt, 2)} USDT · ${signed(review.net_r, 2)}R`
            : "—",
          `${curN} (${ex.current_risk_winning_trades ?? 0}W / ${ex.current_risk_losing_trades ?? 0}L · ${pct(ex.current_risk_win_rate_pct)})`,
          curN
            ? `${signed(ex.current_risk_net_pnl_usdt, 2)} USDT · ${signed(ex.current_risk_net_r, 2)}R · ${Number.isFinite(ex.current_risk_profit_factor) ? `${number(ex.current_risk_profit_factor, 2)}×` : "—"}`
            : "—",
          curN
            ? `${signed(ex.current_risk_avg_win_usdt, 2)} / ${signed(ex.current_risk_avg_loss_usdt, 2)} USDT`
            : "—",
          `${sizeN} (${ex.size_reconciled_winning_trades ?? 0}W / ${ex.size_reconciled_losing_trades ?? 0}L · ${pct(ex.size_reconciled_win_rate_pct)})`,
          sizeN
            ? `${signed(ex.size_reconciled_net_pnl_usdt, 2)} USDT · ${signed(ex.size_reconciled_net_r, 2)}R · ${Number.isFinite(ex.size_reconciled_profit_factor) ? `${number(ex.size_reconciled_profit_factor, 2)}×` : "—"}`
            : "—",
          `${ex.completed_trades ?? 0} (${ex.winning_trades ?? 0}W / ${ex.losing_trades ?? 0}L · ${pct(ex.win_rate_pct)})`,
          signed(ex.net_pnl_usdt, 2),
        ]) {
          add("td", cell, tr);
        }
      }
    }
    if (Array.isArray(channelAnalytics.ladder_cohorts) && channelAnalytics.ladder_cohorts.length) {
      add("h3", "Entry-ladder fill-depth meta-analysis", channelSection);
      add(
        "p",
        "Partitions closed positions by filled entry-ladder depth: E1_only (primary entry only), E1_E2 (first two legs), and E1_E2_E3_full (all three legs filled after 0.60R adverse excursion).",
        channelSection,
      );
      const ladderScroll = add("div", "", channelSection);
      ladderScroll.className = "trade-table-scroll";
      ladderScroll.tabIndex = 0;
      ladderScroll.setAttribute("role", "region");
      ladderScroll.setAttribute("aria-label", "Entry-ladder fill-depth table");
      const ladderTable = add("table", "", ladderScroll);
      add("caption", "Performance by filled entry-ladder depth", ladderTable);
      const ladderHead = add("tr", "", add("thead", "", ladderTable));
      for (const col of [
        "Filled ladder depth",
        "Current risk (W / L · WR)",
        "Current risk Net PnL · R · PF",
        "Current risk Avg Win / Loss · USDT",
        "All-time size-reconciled (W / L · WR)",
        "All-time size-reconciled Net PnL · R · PF",
        "Terminal-certified (W / L · WR)",
        "Terminal Net PnL · USDT",
      ]) {
        add("th", col, ladderHead).scope = "col";
      }
      const ladderBody = add("tbody", "", ladderTable);
      for (const ld of channelAnalytics.ladder_cohorts) {
        const tr = add("tr", "", ladderBody);
        const curN = ld.current_risk_trades ?? 0;
        const sizeN = ld.size_reconciled_trades ?? 0;
        for (const cell of [
          ld.ladder_depth,
          `${curN} (${ld.current_risk_winning_trades ?? 0}W / ${ld.current_risk_losing_trades ?? 0}L · ${pct(ld.current_risk_win_rate_pct)})`,
          curN
            ? `${signed(ld.current_risk_net_pnl_usdt, 2)} USDT · ${signed(ld.current_risk_net_r, 2)}R · ${Number.isFinite(ld.current_risk_profit_factor) ? `${number(ld.current_risk_profit_factor, 2)}×` : "—"}`
            : "—",
          curN
            ? `${signed(ld.current_risk_avg_win_usdt, 2)} / ${signed(ld.current_risk_avg_loss_usdt, 2)} USDT`
            : "—",
          `${sizeN} (${ld.size_reconciled_winning_trades ?? 0}W / ${ld.size_reconciled_losing_trades ?? 0}L · ${pct(ld.size_reconciled_win_rate_pct)})`,
          sizeN
            ? `${signed(ld.size_reconciled_net_pnl_usdt, 2)} USDT · ${signed(ld.size_reconciled_net_r, 2)}R · ${Number.isFinite(ld.size_reconciled_profit_factor) ? `${number(ld.size_reconciled_profit_factor, 2)}×` : "—"}`
            : "—",
          `${ld.completed_trades ?? 0} (${ld.winning_trades ?? 0}W / ${ld.losing_trades ?? 0}L · ${pct(ld.win_rate_pct)})`,
          signed(ld.net_pnl_usdt, 2),
        ]) {
          add("td", cell, tr);
        }
      }
    }
    if (Array.isArray(channelAnalytics.setup_cohorts) && channelAnalytics.setup_cohorts.length) {
      add("h3", "Signal setup (entry type × stop source) meta-analysis", channelSection);
      add(
        "p",
        "Compares MARKET, LIMIT, and RANGE entries paired with trader-supplied explicit stop losses (_TRADER) versus policy-derived default stops (_POLICY).",
        channelSection,
      );
      const setupScroll = add("div", "", channelSection);
      setupScroll.className = "trade-table-scroll";
      setupScroll.tabIndex = 0;
      setupScroll.setAttribute("role", "region");
      setupScroll.setAttribute("aria-label", "Signal setup meta-analysis table");
      const setupTable = add("table", "", setupScroll);
      add("caption", "Performance by entry type and stop-loss source", setupTable);
      const setupHead = add("tr", "", add("thead", "", setupTable));
      for (const col of [
        "Signal setup",
        "Current risk (W / L · WR)",
        "Current risk Net PnL · R · PF",
        "Current risk Avg Win / Loss · USDT",
        "All-time size-reconciled (W / L · WR)",
        "All-time size-reconciled Net PnL · R · PF",
        "Terminal-certified (W / L · WR)",
        "Terminal Net PnL · USDT",
      ]) {
        add("th", col, setupHead).scope = "col";
      }
      const setupBody = add("tbody", "", setupTable);
      for (const st of channelAnalytics.setup_cohorts) {
        const tr = add("tr", "", setupBody);
        const curN = st.current_risk_trades ?? 0;
        const sizeN = st.size_reconciled_trades ?? 0;
        for (const cell of [
          st.setup,
          `${curN} (${st.current_risk_winning_trades ?? 0}W / ${st.current_risk_losing_trades ?? 0}L · ${pct(st.current_risk_win_rate_pct)})`,
          curN
            ? `${signed(st.current_risk_net_pnl_usdt, 2)} USDT · ${signed(st.current_risk_net_r, 2)}R · ${Number.isFinite(st.current_risk_profit_factor) ? `${number(st.current_risk_profit_factor, 2)}×` : "—"}`
            : "—",
          curN
            ? `${signed(st.current_risk_avg_win_usdt, 2)} / ${signed(st.current_risk_avg_loss_usdt, 2)} USDT`
            : "—",
          `${sizeN} (${st.size_reconciled_winning_trades ?? 0}W / ${st.size_reconciled_losing_trades ?? 0}L · ${pct(st.size_reconciled_win_rate_pct)})`,
          sizeN
            ? `${signed(st.size_reconciled_net_pnl_usdt, 2)} USDT · ${signed(st.size_reconciled_net_r, 2)}R · ${Number.isFinite(st.size_reconciled_profit_factor) ? `${number(st.size_reconciled_profit_factor, 2)}×` : "—"}`
            : "—",
          `${st.completed_trades ?? 0} (${st.winning_trades ?? 0}W / ${st.losing_trades ?? 0}L · ${pct(st.win_rate_pct)})`,
          signed(st.net_pnl_usdt, 2),
        ]) {
          add("td", cell, tr);
        }
      }
    }
    if (Array.isArray(channelAnalytics.decision_cohorts) && channelAnalytics.decision_cohorts.length) {
      add("h3", "Post-coverage & extraction disposition audit", channelSection);
      add(
        "p",
        "Partitions every audited post in source_decisions into non-signal commentary, normalized actionable signals, UPDATE_EXISTING position recaps, deterministic evidence-filtered posts, and planning rejections.",
        channelSection,
      );
      const decScroll = add("div", "", channelSection);
      decScroll.className = "trade-table-scroll";
      decScroll.tabIndex = 0;
      decScroll.setAttribute("role", "region");
      decScroll.setAttribute("aria-label", "Post disposition audit table");
      const decTable = add("table", "", decScroll);
      add("caption", "Per-channel source_decisions post disposition audit", decTable);
      const decHead = add("tr", "", add("thead", "", decTable));
      for (const col of [
        "Channel",
        "Audited posts",
        "Actionable signals (%)",
        "Non-signal commentary",
        "UPDATE_EXISTING recaps",
        "Evidence-filtered",
        "Planning rejections",
      ]) {
        add("th", col, decHead).scope = "col";
      }
      const decBody = add("tbody", "", decTable);
      for (const dc of channelAnalytics.decision_cohorts) {
        const tr = add("tr", "", decBody);
        for (const cell of [
          dc.channel,
          `${dc.audited_posts ?? 0}`,
          `${dc.normalized_actionable ?? 0} (${pct(dc.actionable_ratio_pct)})`,
          `${dc.non_signal_commentary ?? 0}`,
          `${dc.update_existing_recap ?? 0}`,
          `${dc.evidence_filtered ?? 0}`,
          `${dc.planning_rejected ?? 0}`,
        ]) {
          add("td", cell, tr);
        }
      }
    }
    if (Array.isArray(channelAnalytics.channel_exit_cohorts) && channelAnalytics.channel_exit_cohorts.length) {
      add("h3", "Channel × exit-profile cross-tabulation", channelSection);
      add(
        "p",
        "Stratifies each channel by exit profile to isolate within-channel A/B arm performance (for example, source_4 on 0.20R control vs 0.15R treatment) from channel-mix effects.",
        channelSection,
      );
      const cxScroll = add("div", "", channelSection);
      cxScroll.className = "trade-table-scroll";
      cxScroll.tabIndex = 0;
      cxScroll.setAttribute("role", "region");
      cxScroll.setAttribute("aria-label", "Channel by exit-profile cross-tabulation table");
      const cxTable = add("table", "", cxScroll);
      add("caption", "Per-channel and exit-profile strategy performance", cxTable);
      const cxHead = add("tr", "", add("thead", "", cxTable));
      for (const col of [
        "Channel",
        "Exit profile",
        "Current risk (W / L · WR)",
        "Current risk Net PnL · R · PF",
        "Current risk Avg Win / Loss · USDT",
        "All-time size-reconciled (W / L · WR)",
        "All-time size-reconciled Net PnL · R · PF",
      ]) {
        add("th", col, cxHead).scope = "col";
      }
      const cxBody = add("tbody", "", cxTable);
      for (const cx of channelAnalytics.channel_exit_cohorts) {
        const tr = add("tr", "", cxBody);
        const curN = cx.current_risk_trades ?? 0;
        const sizeN = cx.size_reconciled_trades ?? 0;
        for (const cell of [
          cx.channel,
          cx.exit_profile,
          `${curN} (${cx.current_risk_winning_trades ?? 0}W / ${cx.current_risk_losing_trades ?? 0}L · ${pct(cx.current_risk_win_rate_pct)})`,
          curN
            ? `${signed(cx.current_risk_net_pnl_usdt, 2)} USDT · ${signed(cx.current_risk_net_r, 2)}R · ${Number.isFinite(cx.current_risk_profit_factor) ? `${number(cx.current_risk_profit_factor, 2)}×` : "—"}`
            : "—",
          curN
            ? `${signed(cx.current_risk_avg_win_usdt, 2)} / ${signed(cx.current_risk_avg_loss_usdt, 2)} USDT`
            : "—",
          `${sizeN} (${cx.size_reconciled_winning_trades ?? 0}W / ${cx.size_reconciled_losing_trades ?? 0}L · ${pct(cx.size_reconciled_win_rate_pct)})`,
          sizeN
            ? `${signed(cx.size_reconciled_net_pnl_usdt, 2)} USDT · ${signed(cx.size_reconciled_net_r, 2)}R · ${Number.isFinite(cx.size_reconciled_profit_factor) ? `${number(cx.size_reconciled_profit_factor, 2)}×` : "—"}`
            : "—",
        ]) {
          add("td", cell, tr);
        }
      }
    }
  }
  if (!history?.available) {
    add("p", "Trade evidence unavailable. No outcomes inferred.");
    return status;
  }
  if (Array.isArray(data.strategy_performance)) {
    const signed = (value) =>
      Number.isFinite(value)
        ? `${value > 0 ? "+" : ""}${value.toFixed(2)}` : "—";
    const scroll = add("div", "");
    scroll.className = "trade-table-scroll";
    scroll.tabIndex = 0;
    const table = add("table", "", scroll);
    add("caption", "Strategy performance · all reconciled completed trades", table);
    const heading = add("tr", "", add("thead", "", table));
    for (const title of [
      "Strategy", "Completed", "Net P&L · USDT",
      "Mean P&L / trade · USDT", "Average win / loss · USDT", "Payoff ratio",
    ])
      add("th", title, heading).scope = "col";
    const body = add("tbody", "", table);
    for (const summary of data.strategy_performance) {
      const tr = add("tr", "", body);
      for (const cell of [
        summary.strategy === "mirror" ? "Mirror" : "Standard",
        summary.completed_trades,
        signed(summary.net_pnl_usdt, 2),
        signed(summary.expectancy_usdt, 2),
        `${signed(summary.avg_win_usdt, 2)} / ${signed(summary.avg_loss_usdt, 2)}`,
        Number.isFinite(summary.avg_win_to_loss_ratio)
          ? `${number(summary.avg_win_to_loss_ratio, 2)}×` : "—",
      ]) add("td", cell, tr);
    }
    add("p", "Includes older completed trades omitted below. Open or unresolved positions are excluded; these historical cohorts are not a matched strategy experiment.");
  }
  const allRows = history.rows ?? [];
  const rows = selectedTradeDate
    ? allRows.filter((trade) => {
        const closed = Date.parse(trade.closed_at);
        return (
          Number.isFinite(closed) &&
          new Date(closed).toISOString().slice(0, 10) === selectedTradeDate
        );
      })
    : allRows;
  add(
    "p",
    `Showing ${rows.length}${selectedTradeDate ? ` closed on ${selectedTradeDate} UTC` : ` of ${history.total_completed ?? "unknown"}`} terminal-certified trades · ${history.omitted_count ?? 0} older rows omitted.`,
  );
  if (selectedTradeDate && history.omitted_count > 0)
    add("p", "Older trade details were omitted; this day's list may be incomplete.");
  if (!rows.length) {
    add(
      "p",
      selectedTradeDate
        ? "No completed trades for this day in the captured trade details."
        : "No terminal-certified trades in this evidence window.",
    );
    return status;
  }
  function tradeTable(trades, parent, caption) {
    const scroll = add("div", "", parent);
    scroll.className = "trade-table-scroll";
    scroll.tabIndex = 0;
    scroll.setAttribute("role", "region");
    scroll.setAttribute(
      "aria-label",
      "Terminal-certified Demo trades, scroll horizontally for all columns",
    );
    const table = add("table", "", scroll);
    add("caption", caption, table);
    const heading = add("tr", "", add("thead", "", table));
    for (const title of [
      "Symbol",
      "Strategy",
      "Side",
      "Quantity",
      "Net PnL · USDT",
      "Net R",
      "Frozen risk · %",
      "Closed · UTC",
    ]) {
      add("th", title, heading).scope = "col";
    }
    const tbody = add("tbody", "", table);
    const signed = (value) =>
      Number.isFinite(value)
        ? `${value > 0 ? "+" : ""}${number(value, 4)}`
        : "Unknown";
    for (const trade of trades) {
      const row = add("tr", "", tbody);
      const date = Date.parse(trade.closed_at);
      for (const value of [
        trade.symbol,
        trade.strategy === "mirror" ? "Mirror" : "Standard",
        trade.side,
        number(trade.quantity, 8),
        signed(trade.net_pnl_usdt),
        signed(trade.net_r),
        number(trade.risk_per_trade_pct),
        Number.isFinite(date) ? new Date(date).toISOString() : "Unknown",
      ]) {
        add("td", value, row);
      }
    }
  }
  const complete = add("details", "");
  complete.open = Boolean(selectedTradeDate) || olderExpanded;
  add(
    "summary",
    `Reconciled strategy trades${selectedTradeDate ? ` · ${selectedTradeDate} UTC` : ""} (${rows.length})`,
    complete,
  );
  tradeTable(rows, complete, "Complete strategy trades · UTC close times");
  return status;
}

function tradeStatusText(data, failed) {
  let text = "";
  if (failed) {
    text = data
      ? "Refresh failed · last available evidence retained. "
      : "Refresh failed · no current evidence available. ";
  }
  const asOf = Date.parse(data?.trade_history?.as_of);
  if (Number.isFinite(asOf)) {
    const age = Date.now() - asOf;
    text += age > 30 * 60 * 1000 || age < -5 * 60 * 1000
      ? "STALE exchange evidence. "
      : "Recent exchange evidence · ";
    text += `Coverage through ${new Date(asOf).toISOString()}. `;
  } else {
    text += "Coverage time unavailable. ";
  }
  return text + "Refresh every minute; publication cadence 15 minutes. This is not a streaming feed.";
}

// Corrections can keep their timestamp. JSON.stringify also loses the sign
// of -0, which the number formatter displays.
function sameTradeData(a, b) {
  if (Object.is(a, b)) return true;
  if (!a || !b || typeof a !== "object" || typeof b !== "object") return false;
  if (Array.isArray(a) !== Array.isArray(b)) return false;
  const keys = Object.keys(a);
  return keys.length === Object.keys(b).length && keys.every(
    key => Object.prototype.hasOwnProperty.call(b, key) && sameTradeData(a[key], b[key]),
  );
}

let selectedTradeDate;
let lastTradeFeed;
let tradeStatus;
let tradeRefreshFailed = false;

function displayTradeFeed(feed, failed = false) {
  if (tradeStatus && sameTradeData(feed, lastTradeFeed)) {
    const text = tradeStatusText(feed, failed);
    if (tradeStatus.textContent !== text) tradeStatus.textContent = text;
  } else {
    // A render can throw after replacing the table. Rebuild on recovery.
    tradeStatus = undefined;
    tradeStatus = renderTradeHistory(feed, failed);
    lastTradeFeed = feed;
  }
  tradeRefreshFailed = failed;
}

window.addEventListener("ccb-balance-day-selected", (event) => {
  const date = event.detail?.date;
  if (typeof date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(date)) return;
  if (date !== selectedTradeDate) tradeStatus = undefined;
  selectedTradeDate = date;
  if (lastTradeFeed) displayTradeFeed(lastTradeFeed, tradeRefreshFailed);
});
let tradeRefreshPending = false;
async function refreshTradeFeed() {
  if (tradeRefreshPending) return;
  tradeRefreshPending = true;
  try {
    const response = await fetch("trades.json", {
      cache: "no-store",
      signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) throw new Error("trade feed unavailable");
    const feed = await response.json();
    if (feed.schema_version !== 1) throw new Error("unsupported trade feed");
    displayTradeFeed(feed);
  } catch (error) {
    displayTradeFeed(lastTradeFeed, true);
  } finally {
    tradeRefreshPending = false;
  }
}

function renderLongRiskExperiment(experiment) {
  if (!experiment?.active) return;
  const metric = metrics.historicalRisk;
  const completed = experiment.completed_position_count;
  const target = experiment.review_target_completed_longs;
  metric.querySelector("h3").textContent = "Demo LONG-risk cohort";
  metric.querySelector("p").textContent =
    `${experiment.planned_count} planned · ${experiment.executed_plan_count} executed · ${experiment.filled_position_count ?? "—"} filled; LONG risk ${experiment.effective_long_risk_pct}% under ${experiment.exit_profile}, SHORT ${experiment.base_risk_pct}%.`;
  metric.querySelector("footer").innerHTML =
    `${completed == null ? "—" : completed}/${target} completed LONGs <b>${experiment.status.replaceAll("_", " ")}</b>`;
}

function renderDemoExitExperiment(experiment) {
  if (!experiment?.active) return;
  const metric = metrics.historicalRisk;
  if (experiment.sizing_cutover)
    metric.querySelector("p").textContent +=
      ` LONG exit cohort starts ${experiment.sizing_cutover}; earlier LONGs and unchanged-size SHORTs are reported separately.`;
  const ab = experiment.randomized_long_ab;
  if (ab?.active) {
    const control = ab.control;
    const treatment = ab.treatment;
    const unknown =
      (control.unknown_time_plan_count ?? 0) +
      (treatment.unknown_time_plan_count ?? 0);
    if (unknown)
      metric.querySelector("p").textContent +=
        ` ${unknown} exit plans have unknown creation times and cannot establish review readiness.`;
    metric.querySelector("p").textContent +=
      ` Randomized LONG exits: ${control.planned_count} control plans at 0.20R vs ${treatment.planned_count} treatment plans at 0.15R; shared LONG sizing policy and portfolio cap.`;
    metric.querySelector("footer").innerHTML =
      `A/B ${control.completed_position_count ?? "—"}/${control.review_target_completed_positions} control · ${treatment.completed_position_count ?? "—"}/${treatment.review_target_completed_positions} treatment completed`;
    return;
  }
  const completed = experiment.completed_position_count;
  const target = experiment.review_target_completed_positions;
  metric.querySelector("p").textContent +=
    ` Payoff exits: ${experiment.planned_count} planned · ${experiment.executed_plan_count} executed.`;
  metric.querySelector("footer").innerHTML +=
    ` · Exit ${completed == null ? "—" : completed}/${target} <b>${experiment.status.replaceAll("_", " ")}</b>`;
}

function renderLongParticipationExperiment(experiment) {
  if (!experiment?.active) return;
  const metric = metrics.historicalRisk;
  if (experiment.sizing_cutover)
    metric.querySelector("p").textContent +=
      ` Participation sizing cohort starts ${experiment.sizing_cutover}; earlier assignments are reported separately.`;
  if (experiment.unknown_time_assignment_count)
    metric.querySelector("p").textContent +=
      ` ${experiment.unknown_time_assignment_count} assignments have unknown creation times and cannot establish review readiness.`;
  const description =
    experiment.assignment_basis && experiment.assignment
      ? experiment.assignment
      : "Historical assignments; randomized provenance was not recorded.";
  metric.querySelector("p").textContent +=
    ` Participation history: ${experiment.take_assigned_count} take / ${experiment.skip_assigned_count} skip LONG assignments; take arm has ${experiment.take_unresolved_count ?? "—"} unresolved. Assignment: ${description}.`;
  const cohorts = Object.entries(experiment.assignment_cohorts ?? {}).filter(
    ([, cohort]) => cohort.planned_count > 0,
  );
  if (cohorts.length) {
    metric.querySelector("p").textContent +=
      ` Separate cohorts: ${cohorts.map(([name, cohort]) => `${name.replaceAll("_", " ")} ${cohort.take_assigned_count} take / ${cohort.skip_assigned_count} skip (${cohort.status.replaceAll("_", " ")})`).join("; ")}.`;
  }
  const footer = metric.querySelector("footer");
  footer.classList.add("has-participation");
  const status = document.createElement("span");
  status.className = "participation-status";
  status.textContent = `Participation ${experiment.take_assigned_count} take assigned · ${experiment.skip_records_valid_count} verified skips · ${experiment.take_completed_position_count ?? "—"} take complete · ${experiment.status.replaceAll("_", " ")}`;
  footer.append(status);
}

function riskNormalizedBreakEvenTargets(pnl) {
  const requiredAvgWin = pnl.break_even_avg_win_r_at_observed_counts;
  const requiredAvgLoss = pnl.break_even_avg_loss_r_at_observed_counts;
  return Number.isFinite(requiredAvgWin) && Number.isFinite(requiredAvgLoss)
    ? `R break-even at observed win/loss counts requires avg winner ≥${requiredAvgWin.toFixed(3)}R or avg loser no worse than ${requiredAvgLoss.toFixed(3)}R, holding the other average fixed.`
    : "";
}

function renderStrategyPnl(pnl) {
  if (!pnl?.available) {
    metrics.profitFactor.querySelector(".provenance").textContent =
      "V2 LEDGER NEEDED";
    metrics.profitFactor.querySelector("h3").textContent = "Profit factor";
    metrics.profitFactor.querySelector("p").textContent =
      "Requires fully reconciled whole-position outcomes.";
    metrics.averageWin.querySelector(".provenance").textContent =
      "V2 LEDGER NEEDED";
    metrics.averageWin.querySelector("strong").textContent = "—";
    metrics.averageWin.querySelector("h3").textContent = "Average win";
    metrics.averageWin.querySelector("p").textContent =
      "Not inferred from partial closed-PnL rows.";
    metrics.averageWin.querySelector("footer").textContent =
      "awaiting reconciled positions";
    return;
  }

  metrics.profitFactor.querySelector(".provenance").textContent =
    "RECONCILED V2";
  metrics.profitFactor.querySelector("strong").innerHTML = Number.isFinite(
    pnl.profit_factor,
  )
    ? `${pnl.profit_factor.toFixed(2)}<small>×</small>`
    : "—";
  metrics.profitFactor.querySelector("h3").textContent = "Profit factor";
  metrics.profitFactor.querySelector("p").textContent =
    `${pnl.expectancy_r.toFixed(3)}R expectancy · ${pnl.expectancy_usdt.toFixed(2)} USDT per position.`;
  metrics.profitFactor.querySelector("footer").textContent =
    `${pnl.position_count} complete positions`;
  metrics.averageWin.querySelector(".provenance").textContent = "RECONCILED V2";
  metrics.averageWin.querySelector("strong").innerHTML =
    pnl.avg_win_usdt == null
      ? "—"
      : `${pnl.avg_win_usdt.toFixed(2)}<small> USDT</small>`;
  metrics.averageWin.querySelector("h3").textContent = "Average win";
  metrics.averageWin.querySelector("p").textContent =
    `Mean net result across ${pnl.positive_count} winning positions.`;
  metrics.averageWin.querySelector("footer").innerHTML =
    `average loss <b>${pnl.avg_loss_usdt == null ? "—" : pnl.avg_loss_usdt.toFixed(2)} USDT</b>`;
  metrics.winRate.querySelector("h3").textContent = "Win rate";
  metrics.winRate.querySelector("strong").innerHTML =
    `${pnl.win_rate_pct.toFixed(2)}<small>%</small>`;
  metrics.winRate.querySelector("p").textContent =
    `${pnl.positive_count} winners from ${pnl.position_count} complete positions.`;
  metrics.winRate.querySelector("footer").innerHTML =
    `avg win <b>${pnl.avg_win_usdt == null ? "—" : pnl.avg_win_usdt.toFixed(2)} USDT</b>`;
  metrics.pnl.querySelector("h3").textContent = "Realized PnL";
  metrics.pnl.querySelector("strong").innerHTML =
    `${pnl.net_pnl_usdt.toFixed(2)}<small> USDT</small>`;
  metrics.pnl.querySelector("p").textContent =
    `${pnl.negative_count} losing positions · avg loss ${pnl.avg_loss_usdt == null ? "—" : pnl.avg_loss_usdt.toFixed(2)} USDT.`;
  metrics.pnl.querySelector("footer").textContent =
    `${pnl.position_count} complete positions · fees included`;

  if (pnl.avg_win_to_loss_ratio > 0) {
    const ratio = pnl.avg_win_to_loss_ratio;
    const breakEven = pnl.break_even_win_rate_pct;
    const panel = document.querySelector(".rr");
    panel.querySelector("header").firstChild.textContent =
      "Observed avg win / avg loss ";
    panel.querySelector("header span").textContent =
      `${ratio.toFixed(2)}× · 1:${(1 / ratio).toFixed(2)}`;
    const blockCi = pnl.performance_bootstrap_95ci?.circular_block_4;
    const breakEvenTargets =
      pnl.break_even_avg_win_usdt_at_observed_counts != null
        ? ` At this observed win/loss count, break-even requires avg win ≥${pnl.break_even_avg_win_usdt_at_observed_counts.toFixed(2)} USDT (+${pnl.avg_win_increase_pct_to_break_even.toFixed(1)}%) or avg loss ≥${pnl.break_even_avg_loss_usdt_at_observed_counts.toFixed(2)} USDT (${pnl.avg_loss_reduction_pct_to_break_even.toFixed(1)}% smaller), holding the other outcome constant.`
        : "";
    const riskSkew =
      pnl.avg_initial_risk_win_usdt != null &&
      pnl.avg_initial_risk_loss_usdt != null
        ? ` Mean initial stop-risk was ${pnl.avg_initial_risk_win_usdt.toFixed(2)} USDT on winners versus ${pnl.avg_initial_risk_loss_usdt.toFixed(2)} USDT on losers; sizing/fill mix therefore matters alongside exit payoff.`
        : "";
    const uncertainty =
      blockCi?.mean_net_pnl_usdt && blockCi?.mean_net_r
        ? ` Four-trade block-bootstrap 95% intervals for mean outcome: ${blockCi.mean_net_pnl_usdt[0].toFixed(2)} to ${blockCi.mean_net_pnl_usdt[1].toFixed(2)} USDT and ${blockCi.mean_net_r[0].toFixed(3)}R to ${blockCi.mean_net_r[1].toFixed(3)}R.`
        : "";
    const costBreakdown =
      Number.isFinite(pnl.gross_price_pnl_usdt) &&
      Number.isFinite(pnl.fees_usdt) &&
      Number.isFinite(pnl.signed_funding_usdt)
        ? ` Gross price P&L ${pnl.gross_price_pnl_usdt.toFixed(2)} USDT; fees ${pnl.fees_usdt.toFixed(2)} USDT; signed funding ${pnl.signed_funding_usdt.toFixed(2)} USDT (${pnl.fee_share_of_abs_gross_pct?.toFixed(1) ?? "—"}% of absolute gross).`
        : "";
    const riskPayoff = pnl.avg_win_to_loss_ratio_r;
    const riskBreakEven = pnl.break_even_win_rate_r_pct;
    const riskPayoffInterval = blockCi?.avg_win_loss_ratio_r
      ? ` Circular-block 95% interval for the R payoff ratio: [${blockCi.avg_win_loss_ratio_r[0].toFixed(2)}, ${blockCi.avg_win_loss_ratio_r[1].toFixed(2)}]×.`
      : "";
    const riskNormalizedSummary =
      Number.isFinite(riskPayoff) && Number.isFinite(riskBreakEven)
        ? ` Risk-normalized payoff: ${pnl.avg_win_r.toFixed(3)}R average winner / ${pnl.avg_loss_r.toFixed(3)}R average loser, ${riskPayoff.toFixed(2)}×; R break-even win rate ${riskBreakEven.toFixed(1)}%. ${riskNormalizedBreakEvenTargets(pnl)}${riskPayoffInterval}`
        : "";
    panel.querySelector("#payoff-summary").textContent =
      `Whole-position net average: winner ${pnl.avg_win_usdt.toFixed(2)} USDT, loser ${pnl.avg_loss_usdt.toFixed(2)} USDT. Net break-even win rate: ${breakEven.toFixed(1)}%; observed: ${pnl.win_rate_pct.toFixed(2)}%. Profit factor: ${pnl.profit_factor.toFixed(2)} · expectancy: ${pnl.expectancy_usdt.toFixed(2)} USDT per position. Partial exits are grouped; fees and funding are included.${riskNormalizedSummary}${costBreakdown}${breakEvenTargets}${riskSkew}${uncertainty}`;
  }
}

function renderSideCohorts(cohorts) {
  const panel = document.querySelector(".side-cohorts");
  if (!panel || !cohorts) return;
  const value = (number, digits = 2) =>
    number == null ? "—" : number.toFixed(digits);
  panel.hidden = false;
  panel.innerHTML = `<h3>Direction breakdown</h3><p class="side-caution">Complete reconciled positions only · small, retrospective cohorts; not a sizing signal.</p><div class="side-grid">${[
    "LONG",
    "SHORT",
  ]
    .map((side) => {
      const p = cohorts[side];
      const riskPayoff = p.avg_win_to_loss_ratio_r;
      const riskBreakEven = p.break_even_win_rate_r_pct;
      const riskBreakEvenTarget = riskNormalizedBreakEvenTargets(p);
      const riskSummary =
        Number.isFinite(riskPayoff) && Number.isFinite(riskBreakEven)
          ? `<small>Net R avg win/loss ${value(p.avg_win_r, 3)} / ${value(p.avg_loss_r, 3)} · payoff ${value(riskPayoff)}× · R break-even ${value(riskBreakEven, 1)}%</small><small>${riskBreakEvenTarget}</small>`
          : "";
      return `<article><b>${side}</b><span>n=${p.position_count}</span><strong>${value(p.win_rate_pct)}% wins</strong><small>Net ${value(p.net_pnl_usdt)} USDT · expectancy ${value(p.expectancy_usdt)} USDT/position</small><small>Avg win/loss ${value(p.avg_win_usdt)} / ${value(p.avg_loss_usdt)} · PF ${value(p.profit_factor)}×</small>${riskSummary}<small>Gross ${value(p.gross_price_pnl_usdt)} · fees ${value(p.fees_usdt)} · funding ${value(p.signed_funding_usdt)} USDT</small><small>At these counts, break-even needs avg win ≥${value(p.break_even_avg_win_usdt_at_observed_counts)} or avg loss ≥${value(p.break_even_avg_loss_usdt_at_observed_counts)} USDT</small><small>Break-even WR ${value(p.break_even_win_rate_pct)}%</small></article>`;
    })
    .join("")}</div>`;
}

function renderFillFollowthrough(summary) {
  if (document.querySelector(".fill-followthrough")) return;
  const section = document.createElement("section");
  section.className = "fill-followthrough shell";
  const horizons = summary?.by_horizon_minutes;
  const value = (number, digits = 3) =>
    number == null ? "—" : number.toFixed(digits);
  const cards = summary?.available
    ? [60, 240]
        .map((minutes) => {
          const sides = horizons?.[String(minutes)] || {};
          return `<div class="followthrough-horizon"><h3>${minutes}m after first fill</h3><div class="followthrough-grid">${[
            "LONG",
            "SHORT",
          ]
            .map((side) => {
              const result = sides[side] || {};
              const interval = result.block4_95;
              const ci = interval
                ? `[${value(interval[0])}, ${value(interval[1])}]R`
                : "—";
              return `<article><b>${side}</b><strong>${value(result.mean_r)}R</strong><small>mean · n=${result.count ?? 0} · ${result.positive_pct == null ? "—" : `${(result.positive_pct * 100).toFixed(0)}% positive`}</small><small>block-4 95% interval ${ci}</small></article>`;
            })
            .join("")}</div></div>`;
        })
        .join("")
    : "<p>Awaiting a forensic fill archive; no follow-through estimate is available.</p>";
  section.innerHTML = `<div class="followthrough-heading"><small class="eyebrow">FILL FOLLOW-THROUGH · EXPLORATORY</small><h2>What did price do after the first fill?</h2><p>Fixed-horizon mark-to-market in initial-stop R · not realized trade P&amp;L.</p></div><div class="followthrough-horizons">${cards}</div><p class="followthrough-note">${summary?.note || "Fixed-horizon mark-to-market in initial-stop R; not realized trade P&amp;L. Awaiting forensic data."}</p>`;
  const method = document.querySelector("#method");
  if (method) method.before(section);
}

function renderBenchmark(data) {
  if (document.querySelector(".benchmark") || !data.benchmark) return;
  const b = data.benchmark;
  const section = document.createElement("section");
  section.className = "benchmark shell";
  section.innerHTML = `<div><small class="eyebrow">PASSIVE BENCHMARK</small><h2>What if we just bought and held BTC?</h2><p>Same start window as the reconciled ledger. Spot BTCUSDT, hourly Bybit candles, no leverage, fees, or rebalancing.</p></div><div class="benchmark-values"><div><strong>${b.return_pct.toFixed(2)}%</strong><small>BTC return</small></div><div><strong>${b.hypothetical_1000_usdt_pnl >= 0 ? "+" : ""}${b.hypothetical_1000_usdt_pnl.toFixed(2)}</strong><small>USDT on $1,000</small></div><div><strong>${b.start_price_usdt.toLocaleString()}</strong><small>start price</small></div><div><strong>${b.end_price_usdt.toLocaleString()}</strong><small>end price</small></div></div><footer>Window: ${new Date(b.start_at).toLocaleDateString()} → ${new Date(b.end_at).toLocaleString()} · benchmark is not directly comparable to realized PnL without starting capital.</footer>`;
  document.querySelector("#method").before(section);
}

function renderOperations(data) {
  if (
    document.querySelector(".live-ops") ||
    !data.engineering ||
    !data.account_pnl_records
  )
    return;
  const e = data.engineering,
    f = data.funnel,
    p = data.account_pnl_records;
  const o = data.account_open_positions;
  const portfolioRisk = o?.portfolio_stop_risk;
  const combinedRisk =
    portfolioRisk?.snapshot_available && portfolioRisk?.risk_bounded
      ? portfolioRisk.combined_stop_risk_usdt
      : null;
  const capText =
    portfolioRisk?.cap_usdt == null
      ? "cap not configured"
      : `cap ${portfolioRisk.cap_usdt.toFixed(2)} USDT`;
  const riskClass = portfolioRisk?.cap_exceeded ? "risk-over" : "";
  const riskDetail = !portfolioRisk?.snapshot_available
    ? " · risk snapshot unavailable"
    : portfolioRisk.risk_bounded
      ? ""
      : " · unbounded or unmatched entry data";
  const entryOrders = o?.open_entry_order_details;
  const orderAge = (minutes) =>
    minutes == null
      ? "age unavailable"
      : minutes < 60
        ? `${minutes}m`
        : minutes < 1440
          ? `${(minutes / 60).toFixed(1)}h`
          : `${(minutes / 1440).toFixed(1)}d`;
  const entryOrderPanel = Array.isArray(entryOrders)
    ? `<div class="entry-orders"><div class="entry-orders-heading"><strong>Open entry orders · ${entryOrders.length}</strong><small>Age vs saved plan TTL; missing TTL is legacy/unknown, not assumed expired.</small></div>${
        entryOrders.length
          ? `<div class="entry-order-list">${entryOrders
              .map((order) => {
                const state =
                  order.ttl_status === "past_ttl"
                    ? "past saved TTL"
                    : order.ttl_status === "no_ttl"
                      ? "no saved TTL"
                      : `within ${order.ttl_minutes}m TTL`;
                return `<div class="entry-order ${order.ttl_status === "past_ttl" ? "entry-order-warning" : ""}"><b>${order.symbol || "Unknown"} ${order.side || ""}</b><span>${orderAge(order.age_minutes)} · ${state}</span><small>${order.qty ?? "—"} remaining · ${order.status || "open"}</small></div>`;
              })
              .join("")}</div>`
          : "<p>No tracked entry orders in this snapshot.</p>"
      }</div>`
    : "";
  const section = document.createElement("section");
  section.className = "live-ops shell";
  const openExposure = o?.snapshot_available
    ? `<div class="open-exposure"><div><strong>${o.position_count}</strong><small>open account positions · ${o.long_count} long / ${o.short_count} short</small></div><div><strong>${o.unrealized_pnl_usdt == null ? "—" : `${o.unrealized_pnl_usdt >= 0 ? "+" : ""}${o.unrealized_pnl_usdt.toFixed(2)} USDT`}</strong><small>unrealized P&amp;L · not realized strategy P&amp;L</small></div><div><strong>${o.estimated_stop_risk_usdt == null ? "—" : `${o.estimated_stop_risk_usdt.toFixed(2)} USDT`}</strong><small>position mark-to-stop estimate · ${o.positions_with_stop}/${o.position_count} stops</small></div><div class="${riskClass}"><strong>${combinedRisk == null ? "—" : `${combinedRisk.toFixed(2)} USDT`}</strong><small>combined gross stop risk · ${portfolioRisk?.entry_order_count ?? "—"} tracked entries · ${capText}${riskDetail}</small></div><div class="exposure-asof">Exchange snapshot · ${portfolioRisk?.as_of ? new Date(portfolioRisk.as_of).toLocaleString() : o.as_of ? new Date(o.as_of).toLocaleString() : "time unavailable"}</div></div>`
    : "";
  const accountSync = p.last_synced_at
    ? new Date(p.last_synced_at).toLocaleString()
    : "unknown";
  const accountFreshness = p.forensic_archive_supplement_count
    ? `cache synced ${accountSync}; ${p.forensic_archive_supplement_count} newer forensic P&amp;L row(s) through ${new Date(p.forensic_archive_as_of).toLocaleString()}`
    : `cache synced ${accountSync}`;
  section.innerHTML = `<div class="ops-heading"><h2>Historical account and execution snapshot</h2><p>account P&amp;L rows · not whole trades · ${accountFreshness}</p></div><div class="ops-grid"><div><strong>${e.source_messages.toLocaleString()}</strong><small>source messages</small></div><div><strong>${f.intents.toLocaleString()}</strong><small>intents</small></div><div><strong>${f.plans.toLocaleString()}</strong><small>plans</small></div><div><strong>${f.actions.toLocaleString()}</strong><small>actions</small></div><div><strong>${f.strategies.toLocaleString()}</strong><small>active strategies</small></div><div><strong>${e.execution_success_pct}%</strong><small>execution success</small></div><div><strong>${p.positive_count} / ${p.negative_count}</strong><small>positive / negative rows</small></div><div><strong>${p.avg_win_usdt?.toFixed(2) ?? "—"}</strong><small>avg positive row · USDT</small></div><div><strong>${p.avg_loss_usdt?.toFixed(2) ?? "—"}</strong><small>avg negative row · USDT</small></div></div>${openExposure}${entryOrderPanel}`;
  document.querySelector("#funnel").before(section);
}
refreshTradeFeed();
// Start both loads now. Only a failed JSON refresh needs to wait for the bundle.
const bundledSnapshot = new Promise((resolve, reject) => {
  const script = document.createElement("script");
  script.src = "data.js";
  script.onload = () => resolve(window.DASHBOARD_DATA);
  script.onerror = reject;
  document.head.appendChild(script);
}).catch(() => null);
hydrateLiveData(bundledSnapshot);
setInterval(refreshTradeFeed, 60000);
