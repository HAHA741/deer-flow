"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useContext, useState } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ThreadContext } from "@/components/workspace/messages/context";
import { useAuth } from "@/core/auth/AuthProvider";
import { useScheduledTasksFeature } from "@/core/features";
import { useI18n } from "@/core/i18n/hooks";
import { availableActions } from "@/core/scheduled-tasks/actions";
import {
  confirmScheduledExtensionDraft,
  fetchScheduledExtensionDraft,
  type ScheduledTaskUpdatePayload,
} from "@/core/scheduled-tasks/api";
import { formatTaskTime } from "@/core/scheduled-tasks/format";
import {
  SCHEDULED_TASKS_KEY,
  useScheduledTask,
  useTriggerScheduledTask,
  useUpdateScheduledTask,
} from "@/core/scheduled-tasks/hooks";
import type { ExtensionDraftCard } from "@/core/scheduled-tasks/tool-result";
import type {
  ScheduledTask,
  ScheduledTaskRun,
} from "@/core/scheduled-tasks/types";

function draftPath(id: string) {
  return `/workspace/scheduled-tasks?draft=${encodeURIComponent(id)}`;
}

export function ExtensionScheduleCard({
  draft,
}: {
  draft: ExtensionDraftCard;
}) {
  const { locale } = useI18n();
  const { user } = useAuth();
  const zh = locale.startsWith("zh");
  const inline = useContext(ThreadContext)?.reviewSchedulesInline;
  const [reviewing, setReviewing] = useState(false);
  const query = useQuery({
    queryKey: ["scheduled-extension-draft", user?.id, draft.id],
    queryFn: ({ signal }) => fetchScheduledExtensionDraft(draft.id, signal),
    enabled: !!user,
    retry: false,
  });
  const taskId = query.data?.task_id;
  if (inline && taskId) return <ConfirmedExtensionSchedule taskId={taskId} />;
  if (inline && reviewing && !taskId) {
    return (
      <ExtensionDraftPanel
        draftId={draft.id}
        onCreated={() => setReviewing(false)}
        onClose={() => setReviewing(false)}
      />
    );
  }
  return (
    <section
      className="bg-card flex items-center justify-between gap-3 rounded-lg border p-4 text-sm"
      aria-label={draft.title}
    >
      <div>
        <p className="font-medium">{draft.title}</p>
        <p className="text-muted-foreground">
          {draft.time} {query.data?.timezone}
        </p>
      </div>
      {inline && !taskId ? (
        <Button variant="outline" size="sm" onClick={() => setReviewing(true)}>
          {zh ? "核对并确认" : "Review schedule"}
        </Button>
      ) : (
        <Button asChild variant="outline" size="sm">
          <Link
            href={
              taskId
                ? `/workspace/scheduled-tasks?task_id=${encodeURIComponent(taskId)}`
                : draftPath(draft.id)
            }
          >
            {taskId
              ? zh
                ? "查看任务"
                : "View task"
              : zh
                ? "确认定时任务"
                : "Review schedule"}
          </Link>
        </Button>
      )}
    </section>
  );
}

function ConfirmedExtensionSchedule({ taskId }: { taskId: string }) {
  const { locale, t } = useI18n();
  const zh = locale.startsWith("zh");
  const st = t.scheduledTasks;
  const query = useScheduledTask(taskId, { live: false });
  const feature = useScheduledTasksFeature();
  const trigger = useTriggerScheduledTask();
  const task = query.data;
  return (
    <section className="bg-card space-y-2 rounded-lg border p-4 text-sm">
      <p className="font-medium">
        {task?.title ?? (zh ? "已创建日报" : "Report scheduled")}
      </p>
      {task?.next_run_at && (
        <p className="text-muted-foreground">
          {zh ? "下次执行 " : "Next run "}
          {formatTaskTime(task.next_run_at, {
            locale,
            timeZone: task.timezone,
            labels: st.time,
          })}{" "}
          {task.timezone}
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        <Button asChild variant="outline" size="sm">
          <Link
            href={`/workspace/scheduled-tasks?task_id=${encodeURIComponent(taskId)}`}
          >
            {zh ? "查看任务" : "View task"}
          </Link>
        </Button>
        {task && feature.running && (
          <Button
            size="sm"
            variant="outline"
            disabled={
              trigger.isPending ||
              availableActions(task, { createBlocked: false }).runNow.disabled
            }
            onClick={() =>
              trigger.mutate(task.id, {
                onSuccess: (result) => {
                  if (result.outcome === "completed")
                    toast.success(st.feedback.trialCompleted);
                  else if (result.outcome === "queued") {
                    toast.info(
                      result.existing
                        ? st.feedback.alreadyQueued
                        : st.feedback.trialQueued,
                    );
                  } else toast.success(st.feedback.trialStarted);
                },
              })
            }
          >
            {st.actions.runNow}
          </Button>
        )}
      </div>
    </section>
  );
}

export function ExtensionDraftPanel({
  draftId,
  onCreated,
  onClose,
}: {
  draftId: string;
  onCreated: (taskId: string) => void;
  onClose: () => void;
}) {
  const { locale } = useI18n();
  const { user } = useAuth();
  const client = useQueryClient();
  const zh = locale.startsWith("zh");
  const queryKey = ["scheduled-extension-draft", user?.id, draftId];
  const query = useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchScheduledExtensionDraft(draftId, signal),
    enabled: !!user,
    retry: false,
  });
  const confirm = useMutation({
    mutationFn: confirmScheduledExtensionDraft,
    onSuccess: async (task, confirmedDraft) => {
      await client.cancelQueries({
        queryKey: SCHEDULED_TASKS_KEY,
        exact: true,
      });
      client.setQueryData(queryKey, { ...confirmedDraft, task_id: task.id });
      client.setQueryData<ScheduledTask[]>(SCHEDULED_TASKS_KEY, (items) => [
        task,
        ...(items ?? []).filter((item) => item.id !== task.id),
      ]);
      void client.invalidateQueries({ queryKey: SCHEDULED_TASKS_KEY });
    },
  });
  const draft = query.data;
  const error = query.error ?? confirm.error;
  return (
    <section
      className="bg-card space-y-3 rounded-lg border p-4"
      aria-label={zh ? "待确认任务" : "Schedule draft"}
    >
      <h2 className="font-medium">
        {draft?.title ?? (zh ? "待确认任务" : "Schedule draft")}
      </h2>
      {error && (
        <p className="text-destructive text-sm" role="alert">
          {error.message}
        </p>
      )}
      {query.isPending && (
        <p role="status">{zh ? "正在读取草稿…" : "Loading draft…"}</p>
      )}
      {draft && (
        <dl className="grid grid-cols-[max-content_minmax(0,1fr)] gap-x-4 gap-y-1 text-sm">
          <dt>{zh ? "每日执行" : "Daily at"}</dt>
          <dd>
            {draft.daily_time} {draft.timezone}
          </dd>
          <dt>Agent</dt>
          <dd>{draft.assistant_id}</dd>
          <dt>{zh ? "接收方式" : "Delivery"}</dt>
          <dd>
            {draft.delivery === "feishu_private"
              ? zh
                ? "飞书私聊"
                : "Feishu direct message"
              : zh
                ? "网页"
                : "Workspace"}
          </dd>
        </dl>
      )}
      <div className="flex gap-2">
        {draft?.task_id ? (
          <Button onClick={() => onCreated(draft.task_id!)}>
            {zh ? "查看任务" : "View task"}
          </Button>
        ) : (
          <Button
            disabled={!draft || confirm.isPending}
            onClick={() => {
              if (draft && !confirm.isPending)
                confirm.mutate(draft, {
                  onSuccess: (task) => onCreated(task.id),
                });
            }}
          >
            {confirm.isPending
              ? zh
                ? "正在确认…"
                : "Confirming…"
              : zh
                ? "确认创建"
                : "Confirm schedule"}
          </Button>
        )}
        <Button variant="ghost" onClick={onClose}>
          {zh ? "关闭" : "Close"}
        </Button>
      </div>
    </section>
  );
}

export function ExtensionScheduleEditor({
  task,
  onSaved,
}: {
  task: ScheduledTask;
  onSaved: (task: ScheduledTask) => void;
}) {
  const { locale, t } = useI18n();
  const update = useUpdateScheduledTask(task.id);
  const [title, setTitle] = useState(task.title);
  const [time, setTime] = useState(() => {
    const cron = task.schedule_spec.cron;
    if (typeof cron !== "string") return "";
    const [minute = "", hour = ""] = cron.split(" ");
    return `${hour.padStart(2, "0")}:${minute.padStart(2, "0")}`;
  });
  return (
    <form
      className="space-y-3"
      onSubmit={(event) => {
        event.preventDefault();
        if (
          update.isPending ||
          !title.trim() ||
          !/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(time)
        )
          return;
        const [hour, minute] = time.split(":").map(Number);
        const cron = `${minute} ${hour} * * *`;
        const payload: ScheduledTaskUpdatePayload = {};
        if (title.trim() !== task.title) payload.title = title.trim();
        if (cron !== task.schedule_spec.cron) payload.schedule_spec = { cron };
        if (Object.keys(payload).length)
          update.mutate(payload, { onSuccess: onSaved });
        else onSaved(task);
      }}
    >
      <label className="grid gap-1 text-sm">
        {locale.startsWith("zh") ? "任务标题" : "Task title"}
        <Input
          value={title}
          required
          maxLength={255}
          onChange={(event) => setTitle(event.target.value)}
        />
      </label>
      <label className="grid gap-1 text-sm">
        {task.timezone}
        <Input
          type="time"
          value={time}
          required
          onChange={(event) => setTime(event.target.value)}
        />
      </label>
      <Button type="submit" disabled={update.isPending || !title.trim()}>
        {t.scheduledTasks.actions.edit}
      </Button>
    </form>
  );
}

export function ExtensionReport({ run }: { run: ScheduledTaskRun }) {
  const { locale } = useI18n();
  const report = run.report;
  if (!report) return null;
  const zh = locale.startsWith("zh");
  const delivery =
    run.delivery === "sent"
      ? zh
        ? "飞书已投递"
        : "Delivered to Feishu"
      : run.delivery === "pending" || run.delivery === "sending"
        ? zh
          ? "飞书待投递"
          : "Feishu delivery pending"
        : run.delivery === "failed"
          ? zh
            ? "飞书投递失败"
            : "Feishu delivery failed"
          : zh
            ? "网页快照"
            : "Workspace snapshot";
  return (
    <details className="mt-2 rounded-md border p-2" data-report-id={report.id}>
      <summary className="cursor-pointer font-medium">
        {report.title} · {delivery}
      </summary>
      <dl className="mt-2 grid grid-cols-[max-content_minmax(0,1fr)] gap-x-3 gap-y-1 text-xs">
        {report.fields.map(([label, value]) => (
          <div className="contents" key={label}>
            <dt>{label}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
      <table className="mt-2 w-full text-left text-xs">
        <thead>
          <tr>
            {report.columns.map((column) => (
              <th scope="col" key={column}>
                {column}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {report.rows.map((cells, row) => (
            <tr key={row}>
              {cells.map((value, column) => (
                <td key={column}>{value}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </details>
  );
}
