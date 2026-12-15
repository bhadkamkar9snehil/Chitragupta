// Background tabs do no polling. On return, refresh once and restart the cadence.
export function pollVisible(load: () => unknown, interval: number) {
  let timer: ReturnType<typeof setInterval> | undefined;
  const resume = () => {
    clearInterval(timer);
    if (document.hidden) return;
    load();
    timer = setInterval(load, interval);
  };
  if (!document.hidden) timer = setInterval(load, interval);
  document.addEventListener("visibilitychange", resume);
  return () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", resume);
  };
}
