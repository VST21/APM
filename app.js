let liveCountdownTimer = null;
let latestState = null;

function getRepoInfo() {
  // Automatically detects <username> and <repo> from https://<username>.github.io/<repo>/
  const hostParts = window.location.hostname.split(".");
  const pathParts = window.location.pathname.split("/").filter(Boolean);
  const owner = hostParts[0] || "";
  const repo = pathParts[0] || "APM";
  return { owner, repo };
}

function startLiveThreeMinuteCountdown(initialSeconds = 180) {
  if (liveCountdownTimer) clearInterval(liveCountdownTimer);

  const daysEl = document.getElementById("days-remaining");
  const progressFill = document.getElementById("progress-fill");
  const statusBadge = document.getElementById("status-badge");
  let remaining = Math.max(0, Math.min(180, Number(initialSeconds)));

  function renderTick() {
    const mins = String(Math.floor(remaining / 60)).padStart(2, "0");
    const secs = String(remaining % 60).padStart(2, "0");
    const pct = (remaining / 180) * 100;

    daysEl.textContent = `${mins}:${secs} / 03:00 mins`;
    progressFill.style.width = `${pct}%`;

    if (remaining === 0) {
      statusBadge.textContent = "RELEASED";
      statusBadge.className = "badge badge-released";
      clearInterval(liveCountdownTimer);
      setTimeout(loadTelemetry, 8000); // Refresh state.json after workflow finishes
    } else {
      remaining -= 1;
    }
  }

  renderTick();
  liveCountdownTimer = setInterval(renderTick, 1000);
}

async function triggerGitHubWorkflow(modeChoice) {
  const statusText = document.getElementById("demo-status-text");
  const patInput = document.getElementById("session-pat-input");
  const token = (patInput.value || sessionStorage.getItem("apm_demo_pat") || "").trim();
  const { owner, repo } = getRepoInfo();

  if (!token) {
    statusText.textContent =
      "No session PAT entered — click 'Open GitHub Actions ↗' to run with demo_mode=" +
      modeChoice +
      ".";
    return false;
  }

  sessionStorage.setItem("apm_demo_pat", token);
  statusText.textContent = `Dispatching monitor.yaml (${modeChoice}) to GitHub Actions...`;

  try {
    const resp = await fetch(
      `https://api.github.com/repos/${owner}/${repo}/actions/workflows/monitor.yaml/dispatches`,
      {
        method: "POST",
        headers: {
          Accept: "application/vnd.github+json",
          Authorization: `Bearer ${token}`,
          "X-GitHub-Api-Version": "2022-11-28",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          ref: "main",
          inputs: { demo_mode: modeChoice },
        }),
      }
    );

    if (resp.status === 204) {
      statusText.textContent =
        modeChoice === "3_mins"
          ? "Triggered! GitHub Actions is running the 3-minute check and will email on expiry."
          : "Restored 60-day production window on GitHub Actions.";
      return true;
    } else {
      statusText.textContent = `GitHub API returned HTTP ${resp.status}. Check token permissions (Actions: Read & Write).`;
      return false;
    }
  } catch (err) {
    statusText.textContent = "Network error dispatching workflow. Use the Actions link instead.";
    return false;
  }
}

function renderProductionState(state) {
  if (liveCountdownTimer) {
    clearInterval(liveCountdownTimer);
    liveCountdownTimer = null;
  }

  const statusBadge = document.getElementById("status-badge");
  const daysEl = document.getElementById("days-remaining");
  const progressFill = document.getElementById("progress-fill");
  const status = (state.status || "UNKNOWN").toUpperCase();

  statusBadge.textContent = status;
  statusBadge.className = "badge";
  if (status === "HEALTHY") statusBadge.classList.add("badge-healthy");
  else if (status === "ALERT") statusBadge.classList.add("badge-alert");
  else if (status === "RELEASED") statusBadge.classList.add("badge-released");
  else statusBadge.classList.add("badge-loading");

  const windowDays = Number(state.window_days || 60);
  const days = Number(state.days_remaining_bucket ?? windowDays);
  const pct = Math.max(0, Math.min(100, (days / windowDays) * 100));
  daysEl.textContent = `${days} / ${windowDays} days`;
  progressFill.style.width = `${pct}%`;
}

async function loadTelemetry() {
  const statusBadge = document.getElementById("status-badge");
  const lastCheckedEl = document.getElementById("last-checked");
  const lastActiveEl = document.getElementById("last-active-bucket");
  const hmacPreviewEl = document.getElementById("hmac-preview");
  const bucketsListEl = document.getElementById("buckets-list");
  const errorBanner = document.getElementById("error-banner");
  const toggle = document.getElementById("demo-mode-toggle");

  try {
    const response = await fetch(`data/state.json?t=${Date.now()}`, {
      cache: "no-store",
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);

    const state = await response.json();
    latestState = state;

    if (state.demo_mode && !toggle.checked) {
      toggle.checked = true;
      document.getElementById("demo-panel").hidden = false;
      document.getElementById("mode-label").textContent = "Mode: 3-Minute Live Demo Window";
    }

    if (toggle.checked) {
      const rem = state.demo_mode ? Number(state.demo_remaining_seconds ?? 180) : 180;
      startLiveThreeMinuteCountdown(rem);
    } else {
      renderProductionState(state);
    }

    lastCheckedEl.textContent = state.last_checked_utc || "--";

    if (typeof state.last_active_epoch_bucket === "number") {
      const coarseDate = new Date(state.last_active_epoch_bucket * 1000)
        .toISOString()
        .slice(0, 10);
      lastActiveEl.textContent = `Coarse Active Window: ${coarseDate} (UTC, jittered)`;
    }

    const sig = state.hmac_sha256 || "";
    hmacPreviewEl.textContent = sig
      ? `HMAC-SHA256: ${sig.slice(0, 16)}…${sig.slice(-8)}`
      : "HMAC-SHA256: Missing";

    const buckets = state.balance_buckets || {};
    const entries = Object.entries(buckets);
    bucketsListEl.innerHTML = "";
    if (entries.length === 0) {
      bucketsListEl.innerHTML = `<span class="muted">No tracked balance buckets yet.</span>`;
    } else {
      for (const [asset, bucket] of entries) {
        const chip = document.createElement("span");
        chip.className = "bucket-chip";
        const label = asset === "SOL" ? "SOL" : asset.toUpperCase();
        chip.textContent = `${label}: 2^${bucket}`;
        bucketsListEl.appendChild(chip);
      }
    }
  } catch (err) {
    statusBadge.textContent = "UNAVAILABLE";
    statusBadge.className = "badge badge-alert";
    errorBanner.hidden = false;
    errorBanner.textContent =
      "Unable to load data/state.json. Run the GitHub Actions workflow at least once to bootstrap state.";
  }
}

document.addEventListener("DOMContentLoaded", () => {
  const { owner, repo } = getRepoInfo();
  const fallbackLink = document.getElementById("fallback-actions-link");
  fallbackLink.href = `https://github.com/${owner}/${repo}/actions/workflows/monitor.yaml`;

  const savedPat = sessionStorage.getItem("apm_demo_pat");
  if (savedPat) {
    document.getElementById("session-pat-input").value = savedPat;
  }

  const toggle = document.getElementById("demo-mode-toggle");
  const demoPanel = document.getElementById("demo-panel");
  const modeLabel = document.getElementById("mode-label");

  toggle.addEventListener("change", async () => {
    if (toggle.checked) {
      modeLabel.textContent = "Mode: 3-Minute Live Demo Window";
      demoPanel.hidden = false;
      startLiveThreeMinuteCountdown(180);
      await triggerGitHubWorkflow("3_mins");
    } else {
      modeLabel.textContent = "Mode: 60-Day Production Window";
      demoPanel.hidden = true;
      if (latestState) renderProductionState(latestState);
      await triggerGitHubWorkflow("60_days");
    }
  });

  document.getElementById("trigger-demo-btn").addEventListener("click", async () => {
    startLiveThreeMinuteCountdown(180);
    await triggerGitHubWorkflow("3_mins");
  });

  loadTelemetry();
});
