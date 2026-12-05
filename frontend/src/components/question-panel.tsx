import { Fragment, useEffect, useRef, useState } from 'react';
import { cn } from '../lib/utils/utils';
import { ArrowDownIcon } from './icons';
import { Markdown } from './markdown';

// Mirrors AskQuestion in tools/ask_user_tool.py (bridge.py splits a form into one question per field).
export interface AskOption {
  label: string;
  description?: string;
  preview?: string; // markdown, rendered alongside the list as the cursor moves onto this option
  canvasLines?: { text: string; color: string | null; bold: boolean; dim: boolean }[][]; // a canvas drawn by bridge.py: lines of styled runs
}

export interface AskQuestion {
  question: string;
  header: string;
  options: AskOption[];   // [] means freeform — the user types an answer
  multiSelect?: boolean;
  kind?: 'choice' | 'edit' | 'scale' | 'rank';
  draft?: string;         // edit, and a form field's default: pre-fills the text box
  numeric?: boolean;      // a form's number field: the answer must parse as a number
  part?: string;          // a form field: "Profile · 2 of 4"
  context?: string;       // a form field: the form's own question
  scale?: { min: number; max: number; step: number; unit?: string; default?: number };
}

export type Answer = string | string[] | number;

export interface PendingQuestion {
  toolCallId: string;
  approvalId: string;
  questions: AskQuestion[];
}

/**
 * The GUI counterpart of the TUI's ask-user flow (tui_native/question_ui_.py). It takes over the composer's
 * slot rather than floating above it: answering IS the input right now, and the transcript above must stay
 * readable while you decide.
 *
 * Answer shapes must match the TUI's exactly — the model receives whatever we build here as the tool result:
 *
 *   freeform      options: []                    → string
 *   single-choice options set, multiSelect false → the chosen label (string)
 *   multi-choice  options set, multiSelect true  → array of chosen labels
 *   edit          kind "edit"                    → the edited text (string)
 *   scale         kind "scale"                   → the number
 *   rank          kind "rank"                    → array of labels in the user's order
 *   number field  numeric true                   → the number
 *
 * Keyed by `header`, asked one at a time in order.
 */
export function QuestionPanel({
  pending,
  onSubmit,
  onCancel,
}: {
  pending: PendingQuestion;
  onSubmit: (answers: Record<string, Answer>) => void;
  onCancel: () => void;
}) {
  const [stage, setStage] = useState(0);
  const [answers, setAnswers] = useState<Record<string, Answer>>({});
  const [text, setText] = useState('');
  const [selected, setSelected] = useState<string[]>([]);
  const [cursor, setCursor] = useState(0);
  const [typing, setTyping] = useState(false);            // "Other" chosen → type a custom answer
  const [picked, setPicked] = useState<string[] | null>(null); // multi-select picks kept alongside the typed text
  const [scaleValue, setScaleValue] = useState(0);
  const [ranked, setRanked] = useState<AskOption[]>([]); // rank: the options in the user's current order
  const [error, setError] = useState('');
  const rangeRef = useRef<HTMLInputElement>(null);
  const textRef = useRef<HTMLTextAreaElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const optionsRef = useRef<HTMLDivElement>(null);
  const [scrollable, setScrollable] = useState(false);

  const questions = pending.questions ?? [];
  const q = questions[stage];

  useEffect(() => {
    const nq = questions[stage];
    setText(nq?.draft ?? '');
    setSelected([]);
    setCursor(0);
    setTyping(false);
    setPicked(null);
    setError('');
    setScaleValue(nq?.scale?.default ?? nq?.scale?.min ?? 0);
    setRanked(nq?.kind === 'rank' ? nq.options : []);
    // Keystrokes have to land here, not in the composer that just went away.
    if (nq?.kind === 'scale') rangeRef.current?.focus();
    else if (nq?.options?.length && nq.kind !== 'edit') panelRef.current?.focus();
    else textRef.current?.focus();
    // Ref is already painted with this stage's options by the time this runs.
    setScrollable(!!optionsRef.current && optionsRef.current.scrollHeight > optionsRef.current.clientHeight);
  }, [stage]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (typing) textRef.current?.focus();
  }, [typing]);

  if (!q) return null;

  // "Other" is always offered after the model's options.
  const OTHER = 'Other';
  const kind = q.kind ?? 'choice';
  const isRank = kind === 'rank';
  const isScale = kind === 'scale';
  const isEdit = kind === 'edit';
  const opts: AskOption[] = isRank
    ? ranked
    : kind === 'choice' && q.options?.length
      ? [...q.options, { label: OTHER, description: 'type your own answer' }]
      : [];
  const isMulti = kind === 'choice' && !!opts.length && !typing && !!q.multiSelect;
  const isSingle = kind === 'choice' && !!opts.length && !typing && !q.multiSelect;
  const isFreeform = isEdit || (kind === 'choice' && (!opts.length || typing));
  const showList = isSingle || isMulti || isRank;
  const hasPreview = showList && opts.some((o) => o.preview || o.canvasLines);
  const cur = hasPreview ? opts[cursor] : undefined;

  const advance = (answer: Answer) => {
    const next = { ...answers, [q.header]: answer };
    setAnswers(next);
    if (stage + 1 >= questions.length) onSubmit(next);
    else setStage(stage + 1);
  };

  const confirmMulti = () => {
    if (!selected.length) return;
    if (!selected.includes(OTHER)) return advance(selected);
    setPicked(selected.filter((l) => l !== OTHER));
    setTyping(true);
  };

  const pickSingle = (label: string) => (label === OTHER ? setTyping(true) : advance(label));

  const submitText = () => {
    const v = text.trim();
    if (!v) return;
    if (q.numeric) {
      const n = Number(v.replace(/,/g, ''));
      return Number.isFinite(n) ? advance(n) : setError('Enter a number');
    }
    advance(picked ? [...picked, v] : v);
  };

  // rank: swap the cursor row with its neighbour; the cursor follows it
  const moveRanked = (to: number) => {
    if (to < 0 || to >= ranked.length) return;
    const next = [...ranked];
    [next[cursor], next[to]] = [next[to], next[cursor]];
    setRanked(next);
    setCursor(to);
  };

  const scaleText = `${scaleValue.toLocaleString()}${q.scale?.unit ? ` ${q.scale.unit}` : ''}`;

  const toggle = (label: string) =>
    setSelected((s) => (s.includes(label) ? s.filter((x) => x !== label) : [...s, label]));

  // Same keys as the TUI's OptionList/SelectionList: arrows move, space
  // toggles in multi-select, enter accepts, escape backs out.
  const onKeyDown = (e: React.KeyboardEvent) => {
    if (!showList) return;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (isRank && e.shiftKey) moveRanked(cursor + 1);
      else setCursor((c) => Math.min(c + 1, opts.length - 1));
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (isRank && e.shiftKey) moveRanked(cursor - 1);
      else setCursor((c) => Math.max(c - 1, 0));
    } else if (e.key === ' ' && isMulti) {
      e.preventDefault();
      toggle(opts[cursor].label);
    } else if (e.key === 'Enter') {
      e.preventDefault();
      if (isRank) advance(ranked.map((o) => o.label));
      else if (isMulti) confirmMulti();
      else pickSingle(opts[cursor].label);
    } else if (e.key === 'Escape') {
      e.preventDefault();
      onCancel();
    }
  };

  const lastStage = stage + 1 >= questions.length;

  return (
    <div
      ref={panelRef}
      tabIndex={-1}
      onKeyDown={onKeyDown}
      className="w-full rounded-2xl border border-border bg-background/95 backdrop-blur-xl shadow-lg outline-none overflow-hidden animate-in fade-in slide-in-from-bottom-2 duration-200"
    >
      {/* The TUI draws the question into the picker's border title; this is
          the same idea — the question labels the control, it isn't a chat
          message. */}
      <div className="flex items-start gap-3 px-4 py-2.5 border-b border-border/60">
        <span className="font-mono text-[10px] uppercase tracking-wide text-muted-foreground/60 shrink-0">
          {q.part ?? q.header}
        </span>
        <span className="text-sm min-w-0">
          {q.question}
          {q.context && <span className="block text-xs text-muted-foreground mt-0.5">{q.context}</span>}
        </span>
        {(scrollable || questions.length > 1) && (
          <span className="ml-auto flex flex-col items-end gap-0.5 shrink-0">
            {questions.length > 1 && (
              <span className="font-mono text-[10px] text-muted-foreground/50 tabular-nums">
                {stage + 1}/{questions.length}
              </span>
            )}
            {scrollable && (
              <span className="flex items-center gap-1 animate-bounce">
                <ArrowDownIcon size={11} className="text-muted-foreground/50" />
                <span className="font-mono text-[10px] text-muted-foreground/50">more below</span>
              </span>
            )}
          </span>
        )}
      </div>

      {showList && (
        <div className={cn('flex min-w-0', hasPreview && 'divide-x divide-border/60')}>
          <div
            ref={optionsRef}
            className={cn(
              'overflow-y-auto py-1',
              hasPreview ? 'w-[40%] shrink-0 max-h-[280px]' : 'w-full max-h-[220px]'
            )}
          >
            {opts.map((opt, i) => {
              const on = selected.includes(opt.label);
              return (
                <button
                  key={opt.label}
                  onMouseEnter={() => setCursor(i)}
                  onClick={() => (isRank ? setCursor(i) : isMulti ? toggle(opt.label) : pickSingle(opt.label))}
                  className={cn(
                    'w-full text-left px-4 py-2 transition-colors flex gap-2.5',
                    i === cursor && 'bg-accent'
                  )}
                >
                  {isRank && (
                    <span className="mt-0.5 w-4 shrink-0 font-mono text-xs text-muted-foreground tabular-nums">{i + 1}</span>
                  )}
                  {isMulti && (
                    <span
                      className={cn(
                        'mt-0.5 grid place-items-center w-3.5 h-3.5 shrink-0 rounded border text-[9px]',
                        on ? 'bg-foreground text-background border-foreground' : 'border-border'
                      )}
                    >
                      {on ? '✓' : ''}
                    </span>
                  )}
                  <span className="min-w-0">
                    <span className="block text-sm">{opt.label}</span>
                    {opt.description && (
                      <span className="block text-xs text-muted-foreground mt-0.5 leading-relaxed">
                        {opt.description}
                      </span>
                    )}
                  </span>
                  {isRank && i === cursor && (
                    <span className="ml-auto flex shrink-0 gap-1">
                      <span role="button" onClick={(e) => { e.stopPropagation(); moveRanked(i - 1); }} className="px-1.5 rounded hover:bg-muted">↑</span>
                      <span role="button" onClick={(e) => { e.stopPropagation(); moveRanked(i + 1); }} className="px-1.5 rounded hover:bg-muted">↓</span>
                    </span>
                  )}
                </button>
              );
            })}
          </div>
          {hasPreview && (
            <div className="flex-1 min-w-0 max-h-[280px] overflow-y-auto px-4 py-3 bg-muted/20 space-y-3">
              {cur?.canvasLines && (
                <pre className="rounded-lg bg-neutral-950 p-3 font-mono text-[11px] leading-[1.15] text-neutral-200 overflow-x-auto">
                  {cur.canvasLines.map((line, r) => (
                    <Fragment key={r}>
                      {line.map((run, k) => (
                        <span
                          key={k}
                          style={{ color: run.color ?? undefined, fontWeight: run.bold ? 700 : undefined, opacity: run.dim ? 0.55 : undefined }}
                        >
                          {run.text}
                        </span>
                      ))}
                      {'\n'}
                    </Fragment>
                  ))}
                </pre>
              )}
              {cur?.preview && (
                <div className="text-xs leading-relaxed [&_pre]:text-[11px]">
                  <Markdown>{cur.preview}</Markdown>
                </div>
              )}
              {!cur?.canvasLines && !cur?.preview && (
                <span className="text-xs text-muted-foreground/50">no preview for this option</span>
              )}
            </div>
          )}
        </div>
      )}

      {isScale && q.scale && (
        <div className="px-4 pt-4 pb-1">
          <div className="mb-2 text-center text-lg font-medium tabular-nums">{scaleText}</div>
          <input
            ref={rangeRef}
            type="range"
            min={q.scale.min}
            max={q.scale.max}
            step={q.scale.step}
            value={scaleValue}
            onChange={(e) => setScaleValue(Number(e.target.value))}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                advance(scaleValue);
              } else if (e.key === 'Escape') {
                e.preventDefault();
                onCancel();
              }
            }}
            className="w-full accent-foreground"
          />
          <div className="flex justify-between font-mono text-[10px] text-muted-foreground/50 tabular-nums">
            <span>{q.scale.min.toLocaleString()}</span>
            <span>{q.scale.max.toLocaleString()}</span>
          </div>
        </div>
      )}

      {isFreeform && (
        <div className="px-3 pt-3">
          <textarea
            ref={textRef}
            value={text}
            onChange={(e) => {
              setText(e.target.value);
              setError('');
            }}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                submitText();
              } else if (e.key === 'Escape') {
                e.preventDefault();
                onCancel();
              }
            }}
            rows={isEdit ? 8 : 2}
            placeholder={q.numeric ? 'type a number…' : 'type your answer…'}
            className="w-full resize-none rounded-xl bg-muted px-3 py-2 text-sm outline-none placeholder:text-muted-foreground/50"
          />
          {error && <div className="px-1 pt-1 text-xs text-red-500">{error}</div>}
        </div>
      )}

      <div className="flex items-center gap-2 px-4 py-2.5">
        <span className="font-mono text-[10px] text-muted-foreground/50">
          {isMulti
            ? `space toggles · enter confirms · ${selected.length} selected`
            : isRank
              ? '↑↓ to move · shift+↑↓ to reorder · enter confirms'
              : isScale
                ? '←→ to adjust · enter confirms'
                : isSingle
                  ? '↑↓ to move · enter selects'
                  : 'enter to answer · shift+enter for a newline'}
        </span>
        <span className="ml-auto flex items-center gap-2">
          <button
            onClick={onCancel}
            className="px-2.5 py-1 text-xs rounded-lg text-muted-foreground hover:bg-muted transition-colors"
          >
            Cancel
          </button>
          {(isMulti || isFreeform || isScale || isRank) && (
            <button
              onClick={() =>
                isMulti ? confirmMulti() : isScale ? advance(scaleValue) : isRank ? advance(ranked.map((o) => o.label)) : submitText()
              }
              disabled={isMulti ? selected.length === 0 : isFreeform ? !text.trim() : false}
              className="px-3 py-1 text-xs rounded-lg bg-foreground text-background hover:opacity-90 transition-opacity disabled:opacity-40"
            >
              {lastStage ? 'Answer' : 'Next'}
            </button>
          )}
        </span>
      </div>
    </div>
  );
}
