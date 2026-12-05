import { useCallback, useEffect, useRef, useState } from "react";
import { fetchModels, validatePath, type ModelOption } from "../lib/api";
import { BACKENDS, EFFORT_LEVELS, defaultLabel } from "../lib/types";
import type {
  AppConfig,
  ContextConfig,
  EffortLevel,
  SandboxCatalog,
} from "../lib/types";
import TagInput from "./TagInput";
import SandboxForm from "./SandboxForm";

interface ContextEditorProps {
  config: AppConfig;
  sandboxCatalog: SandboxCatalog;
  contextName: string | null; // null = new context
  onSave: (name: string, ctx: ContextConfig, isDefault: boolean) => void;
  onDelete: (name: string, purgeHistory: boolean) => void;
  onBack: () => void;
}

type PathStatus = "idle" | "checking" | "valid" | "invalid";

// Mirrors MODEL_CHOICES in backend/claude_sdk/models.py. Aliases are bare:
// the [1m] suffix is redundant on these models and entitlement-gated.  The
// unpinned choice is not here — it is the empty field, named by its placeholder.
const MODELS = [
  { value: "fable", label: "fable" },
  { value: "opus", label: "opus" },
  { value: "sonnet", label: "sonnet" },
  { value: "haiku", label: "haiku" },
] as const;

function usePathValidation() {
  const [status, setStatus] = useState<PathStatus>("idle");
  const timerRef = useRef<ReturnType<typeof setTimeout>>(undefined);

  const check = useCallback((path: string) => {
    if (timerRef.current) clearTimeout(timerRef.current);
    if (!path.trim()) {
      setStatus("idle");
      return;
    }
    setStatus("checking");
    timerRef.current = setTimeout(async () => {
      try {
        const result = await validatePath(path);
        setStatus(result.exists ? "valid" : "invalid");
      } catch {
        setStatus("idle");
      }
    }, 500);
  }, []);

  return { status, check };
}

function useModelOptions(directory: string, enabled: boolean) {
  const [models, setModels] = useState<ModelOption[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout>>(undefined);

  useEffect(() => {
    if (timerRef.current) clearTimeout(timerRef.current);
    if (!enabled) {
      setModels([]);
      setLoading(false);
      setError(null);
      return;
    }
    let cancelled = false;
    timerRef.current = setTimeout(async () => {
      setLoading(true);
      setError(null);
      try {
        const result = await fetchModels(directory);
        if (!cancelled) setModels(result);
      } catch (e) {
        if (!cancelled) {
          setError(e instanceof Error ? e.message : "Failed to fetch models");
          setModels([]);
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    }, 500);

    return () => {
      cancelled = true;
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, [directory, enabled]);

  return { models, loading, error };
}

export default function ContextEditor({
  config,
  sandboxCatalog,
  contextName,
  onSave,
  onDelete,
  onBack,
}: ContextEditorProps) {
  const existing = contextName ? config.contexts[contextName] : undefined;

  const [name, setName] = useState(contextName ?? "");
  const [directory, setDirectory] = useState(existing?.directory ?? "");
  const [description, setDescription] = useState(existing?.description ?? "");
  const [model, setModel] = useState(existing?.model ?? "");
  const [effort, setEffort] = useState<string>(existing?.effort ?? "");
  const [backend, setBackend] = useState(existing?.backend ?? "");
  const [allowedTools, setAllowedTools] = useState<string[]>(
    existing?.allowed_tools ?? [],
  );
  const [disallowedTools, setDisallowedTools] = useState<string[]>(
    existing?.disallowed_tools ?? [],
  );
  const [additionalDirs, setAdditionalDirs] = useState<string[]>(
    existing?.additional_directories ?? [],
  );
  const [defaultForChats, setDefaultForChats] = useState<string>(
    (existing?.default_for_chats ?? []).join(", "),
  );
  const [lockedForChats, setLockedForChats] = useState<string>(
    (existing?.locked_for_chats ?? []).join(", "),
  );
  const [readSources, setReadSources] = useState<string[]>(
    existing?.read_sources ?? [],
  );
  const [sandbox, setSandbox] = useState(existing?.sandbox ?? null);
  const [isDefault, setIsDefault] = useState(
    contextName === config.default_context,
  );
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const [purgeHistory, setPurgeHistory] = useState(false);

  const effectiveBackend = backend || config.backend || "claude_sdk";
  const isOpencode = effectiveBackend === "opencode";

  const dirValidation = usePathValidation();
  const modelOptions = useModelOptions(directory, isOpencode);

  useEffect(() => {
    dirValidation.check(directory);
  }, [directory, dirValidation.check]);

  const handleSave = useCallback(() => {
    if (!name.trim() || !directory.trim() || !description.trim()) return;

    const parseChatIds = (s: string): number[] =>
      s
        .split(",")
        .map((x) => parseInt(x.trim()))
        .filter((x) => !isNaN(x));

    const ctx: ContextConfig = {
      directory,
      description,
      allowed_tools: allowedTools,
      // Every field the editor models is sent on every save, empty ones
      // included: the server preserves keys it was not sent, so omitting a
      // cleared field would restore it from disk instead of clearing it.
      disallowed_tools: disallowedTools,
      model: model.trim() || null,
      effort: (effort as EffortLevel) || null,
      backend: backend.trim() || null,
      additional_directories: additionalDirs.filter((d) => d.trim()),
      default_for_chats: parseChatIds(defaultForChats),
      locked_for_chats: parseChatIds(lockedForChats),
      read_sources: readSources,
      sandbox,
    };
    onSave(name.trim(), ctx, isDefault);
  }, [
    name,
    directory,
    description,
    model,
    effort,
    backend,
    allowedTools,
    disallowedTools,
    additionalDirs,
    defaultForChats,
    lockedForChats,
    readSources,
    sandbox,
    isDefault,
    onSave,
  ]);

  const readSourceOptions = config.read_source_options ?? [];

  const canSave =
    name.trim() !== "" &&
    directory.trim() !== "" &&
    description.trim() !== "";

  return (
    <>
      <div className="app-header">
        <button type="button" className="app-header-back" onClick={onBack}>
          &lsaquo; Back
        </button>
        <h1>{contextName ? "Edit Context" : "New Context"}</h1>
        <div style={{ width: 48 }} />
      </div>

      <div className="form-section">
        <div className="form-group">
          <label className="form-label">Name</label>
          <input
            className="form-input"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="my-project"
            disabled={contextName !== null}
          />
        </div>

        <div className="form-group">
          <label className="form-label">Directory</label>
          <input
            className={`form-input${dirValidation.status === "valid" ? " valid" : dirValidation.status === "invalid" ? " error" : ""}`}
            value={directory}
            onChange={(e) => setDirectory(e.target.value)}
            placeholder="/home/user/project"
          />
          {dirValidation.status === "checking" && (
            <span className="form-hint">Checking path...</span>
          )}
          {dirValidation.status === "valid" && (
            <span className="form-hint valid">Directory exists</span>
          )}
          {dirValidation.status === "invalid" && (
            <span className="form-hint error">Directory not found</span>
          )}
        </div>

        <div className="form-group">
          <label className="form-label">Description</label>
          <input
            className="form-input"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            placeholder="What this context is for"
          />
        </div>

        <div className="form-group">
          <label className="form-label">Backend</label>
          <select
            className="form-input"
            value={backend}
            onChange={(e) => setBackend(e.target.value)}
          >
            <option value="">
              Inherit default ({config.backend ?? "claude_sdk"})
            </option>
            {BACKENDS.map((b) => (
              <option key={b} value={b}>
                {b}
              </option>
            ))}
          </select>
        </div>

        <div className="form-group">
          <label className="form-label">Model</label>
          {isOpencode ? (
            <>
              <input
                className="form-input"
                list="model-options"
                value={model}
                onChange={(e) => setModel(e.target.value)}
                placeholder="provider/model, e.g. openai/gpt-6.1-sol"
              />
              <datalist id="model-options">
                {modelOptions.models.map((m) => (
                  <option key={m.value} value={m.value}>
                    {m.label}
                  </option>
                ))}
              </datalist>
              {modelOptions.loading && (
                <span className="form-hint">
                  Loading models from OpenCode...
                </span>
              )}
              {modelOptions.error && (
                <span className="form-hint error">
                  Could not load OpenCode models; manual entry still works.
                </span>
              )}
            </>
          ) : (
            <>
              <input
                className="form-input"
                list="model-options"
                value={model}
                onChange={(e) => setModel(e.target.value)}
                placeholder={`${defaultLabel(effectiveBackend)}, or e.g. claude-opus-4-8`}
              />
              <datalist id="model-options">
                {MODELS.map((m) => (
                  <option key={m.value} value={m.value}>
                    {m.label}
                  </option>
                ))}
              </datalist>
            </>
          )}
        </div>

        <div className="form-group">
          <label className="form-label">Effort</label>
          <select
            className="form-input"
            value={effort}
            onChange={(e) => setEffort(e.target.value)}
          >
            <option value="">{defaultLabel(effectiveBackend)}</option>
            {EFFORT_LEVELS.map((level) => (
              <option key={level} value={level}>
                {level}
              </option>
            ))}
          </select>
          <span className="form-hint">Thinking effort level for this context</span>
        </div>

        <div className="form-group">
          <label className="form-label">Allowed Tools</label>
          <TagInput values={allowedTools} onChange={setAllowedTools} />
        </div>

        <div className="form-group">
          <label className="form-label">Disallowed Tools</label>
          <TagInput values={disallowedTools} onChange={setDisallowedTools} />
          <span className="form-hint">
            Tools blocked in this context, even if otherwise allowed
          </span>
        </div>

        <div className="form-group">
          <label className="form-label">Additional Directories</label>
          <div className="list-input-items">
            {additionalDirs.map((d, i) => (
              <div key={i} className="list-input-row">
                <input
                  className="form-input"
                  value={d}
                  onChange={(e) => {
                    const next = [...additionalDirs];
                    next[i] = e.target.value;
                    setAdditionalDirs(next);
                  }}
                  placeholder="/path/to/directory"
                />
                <button
                  type="button"
                  className="list-input-remove"
                  onClick={() =>
                    setAdditionalDirs(additionalDirs.filter((_, j) => j !== i))
                  }
                >
                  x
                </button>
              </div>
            ))}
          </div>
          <button
            type="button"
            className="add-btn"
            onClick={() => setAdditionalDirs([...additionalDirs, ""])}
          >
            + Add Directory
          </button>
        </div>

        <div className="form-group">
          <label className="form-label">Default for Chats</label>
          <input
            className="form-input"
            value={defaultForChats}
            onChange={(e) => setDefaultForChats(e.target.value)}
            placeholder="Comma-separated chat IDs"
          />
          <span className="form-hint">
            Chat IDs that default to this context
          </span>
        </div>

        <div className="form-group">
          <label className="form-label">Locked for Chats</label>
          <input
            className="form-input"
            value={lockedForChats}
            onChange={(e) => setLockedForChats(e.target.value)}
            placeholder="Comma-separated chat IDs"
          />
          <span className="form-hint">
            Chat IDs locked to this context (cannot switch)
          </span>
        </div>

        {readSourceOptions.length > 0 && (
          <div className="form-group">
            <label className="form-label">Read Conversations</label>
            {readSourceOptions.map((source) => {
              const on = readSources.includes(source);
              return (
                <div key={source} className="form-toggle-row">
                  <span className="form-toggle-label">{source}</span>
                  <button
                    type="button"
                    className={`toggle${on ? " on" : ""}`}
                    onClick={() =>
                      setReadSources(
                        on
                          ? readSources.filter((s) => s !== source)
                          : [...readSources, source],
                      )
                    }
                  />
                </div>
              );
            })}
            <span className="form-hint">
              Lets the agent list chats on your phone and ask to read one.
              You approve every read.
            </span>
          </div>
        )}

        <div className="form-toggle-row">
          <span className="form-toggle-label">Default Context</span>
          <button
            type="button"
            className={`toggle${isDefault ? " on" : ""}`}
            onClick={() => setIsDefault(!isDefault)}
          />
        </div>

        <SandboxForm
          sandbox={sandbox}
          catalog={sandboxCatalog}
          onChange={setSandbox}
        />
      </div>

      {contextName && (
        <div className="delete-section">
          {!confirmingDelete ? (
            <button
              type="button"
              className="btn btn-danger"
              style={{ width: "100%" }}
              onClick={() => {
                if (
                  Object.keys(config.contexts).length <= 1
                ) {
                  alert("Cannot delete the last context");
                  return;
                }
                setConfirmingDelete(true);
              }}
            >
              Delete Context
            </button>
          ) : (
            <div className="delete-confirm">
              <p className="delete-confirm-title">
                Delete context "{contextName}"?
              </p>
              {existing?.sandbox && (
                <>
                  <div className="form-toggle-row">
                    <span className="form-toggle-label">
                      Also delete conversation history and memory
                    </span>
                    <button
                      type="button"
                      className={`toggle${purgeHistory ? " on" : ""}`}
                      onClick={() => setPurgeHistory(!purgeHistory)}
                    />
                  </div>
                  <span className="form-hint">
                    {purgeHistory
                      ? "Deleted for good when you save."
                      : "Kept on disk. A context re-added under this name picks it up again."}
                  </span>
                </>
              )}
              <div className="delete-confirm-actions">
                <button
                  type="button"
                  className="btn btn-secondary"
                  onClick={() => {
                    setConfirmingDelete(false);
                    setPurgeHistory(false);
                  }}
                >
                  Cancel
                </button>
                <button
                  type="button"
                  className="btn btn-danger"
                  onClick={() =>
                    onDelete(contextName, !!existing?.sandbox && purgeHistory)
                  }
                >
                  Delete
                </button>
              </div>
            </div>
          )}
        </div>
      )}

      <div className="save-footer">
        <button
          type="button"
          className="btn btn-secondary"
          onClick={onBack}
        >
          Cancel
        </button>
        <button
          type="button"
          className="btn btn-success"
          onClick={handleSave}
          disabled={!canSave}
        >
          {contextName ? "Save" : "Create"}
        </button>
      </div>
    </>
  );
}
