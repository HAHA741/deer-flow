"use client";

import Link from "next/link";
import { useCallback, useRef, useState } from "react";

import { usePromptInputController } from "@/components/ai-elements/prompt-input";
import ChatPage from "@/components/workspace/chats/chat-page";
import { ChatProviders } from "@/components/workspace/chats/chat-providers";
import { useAuth } from "@/core/auth/AuthProvider";
import { useFrontendExtensions } from "@/core/extensions/hooks";
import { pluginPages, pluginPageTitle } from "@/core/extensions/pages";
import { useI18n } from "@/core/i18n/hooks";
import { useModels } from "@/core/models/hooks";

import { PluginSurfaces } from "./plugin-surfaces";
import { WorkspaceSidebarTrigger } from "./workspace-sidebar-trigger";

type ConversationSurface = {
  namespace: string;
  surfaceId: string;
};

export function PluginConversationPage({
  namespace,
  surfaceId,
}: ConversationSurface) {
  const query = useFrontendExtensions();
  const { user } = useAuth();
  const { locale, t } = useI18n();
  const page = pluginPages(query.data ?? []).find(
    ({ contribution, surface }) =>
      contribution.namespace === namespace &&
      surface.id === surfaceId &&
      surface.slot === "conversation",
  );

  if (!page) {
    return (
      <div className="flex items-center gap-3 px-4 py-3">
        <WorkspaceSidebarTrigger className="md:hidden" />
        <p role={query.isPending ? "status" : "alert"}>
          {query.isPending
            ? t.extensions.pageLoading
            : t.extensions.pageUnavailable}
        </p>
      </div>
    );
  }
  return (
    <ChatProviders key={`${user?.id}:${namespace}:${surfaceId}`}>
      <PluginConversation
        namespace={namespace}
        surfaceId={surfaceId}
        title={pluginPageTitle(page.surface, locale)}
      />
    </ChatProviders>
  );
}

function PluginConversation({
  namespace,
  surfaceId,
  title,
}: ConversationSurface & { title: string }) {
  const [ready, setReady] = useState(false);
  const { locale } = useI18n();
  const { models, isLoading, error } = useModels();
  const chat = useRef<HTMLDivElement>(null);
  const { textInput } = usePromptInputController();
  const setInput = useRef(textInput.setInput);
  setInput.current = textInput.setInput;
  const setDraft = useCallback((text: string) => {
    setInput.current(text);
    chat.current?.querySelector("textarea")?.focus();
  }, []);

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="shrink-0 border-b px-4 py-3 md:px-8">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
          <h1 className="text-lg font-semibold">{title}</h1>
          <PluginSurfaces
            slot="conversation"
            namespace={namespace}
            surfaceId={surfaceId}
            setConversationDraft={setDraft}
            setConversationReady={setReady}
          />
        </div>
        {!isLoading && !error && models.length === 0 && (
          <p role="status" className="text-muted-foreground mt-2 text-sm">
            {locale.startsWith("zh")
              ? "发送消息前请先"
              : "Before sending a message, "}
            <Link
              className="underline underline-offset-4"
              href="?settings=models"
            >
              {locale.startsWith("zh")
                ? "配置对话模型"
                : "configure a chat model"}
            </Link>
          </p>
        )}
      </div>
      <div ref={chat} className="min-h-0 flex-1">
        <ChatPage extensionConversation={{ namespace, surfaceId, ready }} />
      </div>
    </div>
  );
}
