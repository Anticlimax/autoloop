import { createFileRoute } from "@tanstack/react-router";

// The _chat layout owns ChatView so draft promotion keeps it mounted.
export const Route = createFileRoute("/_chat/$environmentId/$threadId")({
  validateSearch: (search): { autoLoopProject?: string } =>
    typeof search.autoLoopProject === "string" && /^[\w-]{1,128}$/.test(search.autoLoopProject)
      ? { autoLoopProject: search.autoLoopProject }
      : {},
});
