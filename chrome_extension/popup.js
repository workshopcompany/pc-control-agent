const $ = (id) => document.getElementById(id);

async function refresh() {
  const stored = await chrome.storage.local.get(["token", "profileLabel", "port"]);
  if (stored.profileLabel) $("label").value = stored.profileLabel;
  if (stored.token) $("token").value = stored.token;
  if (stored.port) $("port").value = stored.port;
  try {
    const status = await chrome.runtime.sendMessage({ type: "bridge-status" });
    $("status").textContent = status && status.connected
      ? "연결됨 — 프로필: " + (status.profileLabel || "(이름 없음)")
      : "연결 안 됨 — PC 프로그램이 켜져 있는지, 토큰이 맞는지 확인하세요.";
  } catch (e) {
    $("status").textContent = "상태 확인 실패: " + e.message;
  }
}

$("save").addEventListener("click", async () => {
  await chrome.storage.local.set({
    profileLabel: $("label").value.trim(),
    token: $("token").value.trim(),
    port: Number($("port").value) || 18767,
  });
  await chrome.runtime.sendMessage({ type: "bridge-reconnect" });
  setTimeout(refresh, 800);
});

refresh();
