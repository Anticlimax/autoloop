import type { EnvironmentId } from "@t3tools/contracts";
import { Link, useSearch } from "@tanstack/react-router";
import { T } from "gt-react";
import { ChevronLeft } from "lucide-react";

export function AutoLoopProjectLink({ environmentId }: { environmentId: EnvironmentId }) {
  const autoLoopProject = useSearch({
    strict: false,
    select: (search) => search.autoLoopProject,
  });
  if (!autoLoopProject) return null;
  return (
    <Link
      to="/autoloop"
      search={{ host: environmentId }}
      hash={"/projects/" + encodeURIComponent(autoLoopProject)}
      className="inline-flex shrink-0 items-center gap-1 rounded-sm text-sm text-muted-foreground hover:text-foreground"
    >
      <ChevronLeft className="size-4" aria-hidden="true" />
      <T>Back to AutoLoop</T>
    </Link>
  );
}
