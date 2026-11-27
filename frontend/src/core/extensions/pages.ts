import type { PluginSurface } from "./contracts";
import { activeFrontendExtensions, type LoadedContribution } from "./registry";

/** Plugins register identifiers, never arbitrary host paths or external links. */
export function pluginPagePath(namespace: string, surfaceId: string) {
  return `/workspace/extensions/${encodeURIComponent(namespace)}/${encodeURIComponent(surfaceId)}`;
}

export function pluginConversationPath(
  namespace: string,
  surfaceId: string,
  threadId = "new",
) {
  return `${pluginPagePath(namespace, surfaceId)}/chats/${encodeURIComponent(threadId)}`;
}

export function pluginPageTitle(surface: PluginSurface, locale: string) {
  return (
    (locale.startsWith("zh") ? surface.navigation?.labelZh : undefined) ??
    surface.navigation?.label ??
    surface.title
  );
}

export function pluginPages(entries: LoadedContribution[]) {
  return activeFrontendExtensions(entries).flatMap(
    ({ contribution, extension }) =>
      (extension.surfaces ?? []).map((surface) => ({
        contribution,
        surface,
        href:
          surface.slot === "conversation"
            ? pluginConversationPath(contribution.namespace, surface.id)
            : pluginPagePath(contribution.namespace, surface.id),
        icon: surface.navigation?.icon ?? extension.icon,
      })),
  );
}
