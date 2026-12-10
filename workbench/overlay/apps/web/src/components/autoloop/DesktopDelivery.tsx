import { useEffect, useState } from "react";
import { Button } from "../ui/button";

type FileAction = "preview" | "open" | "reveal";
interface LocalDeliveryFile {
  id: string;
  name: string;
  image: boolean;
  reason?: string;
}

declare global {
  interface Window {
    autoLoopDesktop?: {
      files(task: string): Promise<LocalDeliveryFile[]>;
      file(task: string, id: string, action: FileAction): Promise<string | null>;
    };
  }
}

export function DesktopDelivery({ task }: { task: string }) {
  const desktop = window.autoLoopDesktop;
  const [files, setFiles] = useState<LocalDeliveryFile[]>();
  const [error, setError] = useState("");
  const [preview, setPreview] = useState<{ name: string; src: string }>();
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);

  // oxlint-disable-next-line t3code/no-unreasoned-state-sync -- reads delivery files from the desktop bridge
  useEffect(() => {
    let active = true;
    void desktop?.files(task).then(
      (value) => {
        if (active) setFiles(value);
      },
      (reason: unknown) => {
        if (active) setError(String(reason));
      },
    );
    return () => {
      active = false;
    };
  }, [desktop, revision, task]);

  if (!desktop) return null;

  async function act(file: LocalDeliveryFile, action: FileAction) {
    setBusy(true);
    setError("");
    const outcome = await desktop?.file(task, file.id, action).then(
      (src) => ({ src, error: "" }),
      (reason: unknown) => ({ src: null, error: String(reason) }),
    );
    if (outcome?.src) setPreview({ name: file.name, src: outcome.src });
    if (outcome?.error) setError(outcome.error);
    setBusy(false);
  }

  return (
    <section>
      <h3>本机交付文件</h3>
      {!files && !error && <p role="status">正在检查本机交付文件…</p>}
      {files?.length === 0 && <p>任务记录没有可打开的本机文件路径。</p>}
      <ul className="grid gap-2">
        {files?.map((file) => (
          <li key={file.id} className="grid gap-1">
            <span className="break-all">{file.name}</span>
            {file.reason ? (
              <p>{file.reason}</p>
            ) : (
              <div className="flex flex-wrap gap-1">
                {file.image && (
                  <Button
                    size="xs"
                    variant="outline"
                    disabled={busy}
                    onClick={() => void act(file, "preview")}
                  >
                    预览截图
                  </Button>
                )}
                <Button
                  size="xs"
                  variant="outline"
                  disabled={busy}
                  onClick={() => void act(file, "open")}
                >
                  打开文件
                </Button>
                <Button
                  size="xs"
                  variant="outline"
                  disabled={busy}
                  onClick={() => void act(file, "reveal")}
                >
                  在 Finder 中显示
                </Button>
              </div>
            )}
          </li>
        ))}
      </ul>
      {preview && (
        <div className="mt-2 grid justify-items-start gap-2">
          <img
            className="max-h-80 max-w-full object-contain"
            src={preview.src}
            alt={preview.name}
          />
          <Button size="xs" variant="outline" onClick={() => setPreview(undefined)}>
            关闭截图
          </Button>
        </div>
      )}
      {error && <p role="alert">{error}</p>}
      {(error || files?.some((file) => file.reason)) && (
        <Button
          size="xs"
          variant="outline"
          onClick={() => {
            setError("");
            setRevision((value) => value + 1);
          }}
        >
          重新检查文件
        </Button>
      )}
    </section>
  );
}
