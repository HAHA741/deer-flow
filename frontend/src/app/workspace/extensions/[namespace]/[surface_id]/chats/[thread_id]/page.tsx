import { PluginConversationPage } from "@/components/workspace/plugin-conversation-page";

export default async function ExtensionChatPage({
  params,
}: {
  params: Promise<{ namespace: string; surface_id: string }>;
}) {
  const { namespace, surface_id } = await params;
  return (
    <PluginConversationPage namespace={namespace} surfaceId={surface_id} />
  );
}
