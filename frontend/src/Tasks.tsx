import { useEffect, useState } from "react";
import { ApiError, get, request, write } from "./api";
import { pendingTask, type Task } from "./domain";
import { Button, statusText, useRequest } from "./ui";

async function watch(id: string, signal: AbortSignal, notify: (task: Task) => void) {
  const path = "/tasks/" + id;
  let attempts = 0;
  let last = "";
  while (!signal.aborted) {
    try {
      const task = await get<Task>(path);
      if (signal.aborted) return;
      notify(task);
      if (!pendingTask(task.status)) return;
      last = task.last_event_id;
      if (attempts < 3) {
        const controller = new AbortController();
        let timer = window.setTimeout(() => controller.abort(), 45000);
        try {
          const res = await request(path + "/events", {
            headers: { Accept: "text/event-stream", "Last-Event-ID": last },
            signal: AbortSignal.any([signal, controller.signal]),
          });
          const reader = res.body?.pipeThrough(new TextDecoderStream()).getReader();
          if (!reader) continue;
          let buffer = "";
          while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            clearTimeout(timer);
            timer = window.setTimeout(() => controller.abort(), 45000);
            buffer += value;
            const frames = buffer.replaceAll("\r\n","\n").split("\n\n");
            buffer = frames.pop()!;
            for (const frame of frames) {
              const data = frame.match(/^data: *(.*)$/m)?.[1];
              if (!data || !frame.includes("stage_changed")) continue;
              const stage = JSON.parse(data);
              if (!pendingTask(stage.status)) {
                notify(await get<Task>(path));
                return;
              }
              notify({ ...task, ...stage });
            }
          }
        } finally {
          clearTimeout(timer);
          controller.abort();
        }
      }
    } catch (error) {
      if (error instanceof ApiError && [401,403,404].includes(error.status)) throw error;
    }
    attempts++;
    if (signal.aborted) return;
    const delay = attempts < 3 ? attempts * 3000 : Math.min(10000, 2000 * (attempts - 2));
    await new Promise(resolve => setTimeout(resolve, delay));
  }
}

export function Progress({ id, done, cancel = false }: { id: string; done: () => void; cancel?: boolean }) {
  const [task, setTask] = useState<Task>();
  const [failed, setFailed] = useState(false);
  const { pending, run, message } = useRequest();
  useEffect(() => {
    const controller = new AbortController();
    void watch(id, controller.signal, current => {
      if (controller.signal.aborted) return;
      setTask(current);
      if (!pendingTask(current.status)) done();
    }).catch(() => setFailed(true));
    return () => controller.abort();
  }, [id]);
  return <div className="grid">
    <p role="status">{failed ? "无法读取进度，请重新核对身份。" : task ?
      `${statusText(task.status)} · ${task.completed_units} / ${task.total_units}${task.cancel_requested ? " · 已申请取消" : ""}` : "正在查询进度"}</p>
    {cancel && task && pendingTask(task.status) && !task.cancel_requested && <Button className="light" disabled={pending}
      onClick={() => void run(async () => {
        await write("/tasks/" + id + "/cancel", { reason: "USER_REQUEST" });
        const next = await get<Task>("/tasks/" + id);
        setTask(next);
        if (!pendingTask(next.status)) done();
      })}>取消我的任务</Button>}
    {message && <p role="alert">{message}</p>}
  </div>;
}
