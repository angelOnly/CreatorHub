// 提交成功只表示入队。后续只轮询只读接口，网络失败时不重放原操作。
export async function jobResult(response, data) {
  if (response.status !== 202 || !data?.job_id || data.status !== "queued") return data;
  const id = data.job_id;
  window.dispatchEvent(new CustomEvent("creatorhub:job", {detail:id}));
  for (;;) {
    await new Promise(resolve => setTimeout(resolve, 1000));
    let state;
    try {
      const reply = await fetch("/api/jobs/" + id, {signal:AbortSignal.timeout(12000)});
      if (!reply.ok) throw new Error();
      state = await reply.json();
    } catch {
      throw new Error("任务已提交，暂时读不到结果。请在账号菜单的「后台任务」中核对，勿重复提交。");
    }
    if (state.result?.task_key && state.operation === "collect" &&
        ["running","completed"].includes(state.status)) return state.result;
    if (["queued","running"].includes(state.status)) continue;
    window.dispatchEvent(new CustomEvent("creatorhub:job"));
    if (state.status === "completed") return state.result;
    throw new Error(state.error || "任务已取消");
  }
}
