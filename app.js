async function loadTelemetry() {
  const statusBadge = document.getElementById("status-badge");
  const daysEl = document.getElementById("days-remaining");
  const progressFill = document.getElementById("progress-fill");
  const lastCheckedEl = document.getElementById("last-checked");
  const lastActiveEl = document.getElementById("last-active-bucket");
  const hmacPreviewEl = document.getElementById("hmac-preview");
  const bucketsListEl = document.getElementById("buckets-list");
  const errorBanner = document.getElementById("error-banner");

  try {
    const response = await fetch(`data/state.json?t=${Date.now()}`, {
      cache: "no-store",
    });
    if (!response.ok) {
      throw new Error(`HTTP ${response.status}`);
    }

    const state = await response.json();
    const status = (state.status || "UNKNOWN").toUpperCase();

    statusBadge.textContent = status;
    statusBadge.className = "badge";
    if (status === "HEALTHY") statusBadge.classList.add("badge-healthy");
    else if (status === "ALERT") statusBadge.classList.add("badge-alert");
    else if (status === "RELEASED") statusBadge.classList.add("badge-released");
    else statusBadge.classList.add("badge-loading");

    const days = Number(state.days_remaining_bucket ?? 0);
    const pct = Math.max(0, Math.min(100, (days / 180) * 100));
    daysEl.textContent = `${days} / 180 days`;
    progressFill.style.width = `${pct}%`;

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

document.addEventListener("DOMContentLoaded", loadTelemetry);