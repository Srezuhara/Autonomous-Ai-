import { useEffect, useState } from 'react';
import { AnimatePresence, motion } from 'framer-motion';
import { X, Globe, EyeOff, AlertTriangle } from 'lucide-react';
import { dialogIn, backdropIn } from '../../lib/motion';
import { useFocusTrap } from '../../hooks/useFocusTrap';
import { api, ApiError } from '../../api/client';
import type { Publication, SecretFinding } from '../../api/client';
import './RebuildModal.css';
import './PublishModal.css';

/**
 * PublishModal — put a project in the public gallery, or take it out (Phase 32).
 *
 * Publishing pins THIS build: a later refine does not go public until the
 * owner publishes again. The prompt becomes public, so the checkbox saying so
 * is required, not decorative — the server refuses without it.
 *
 * A 422 from the secret scan lists its findings as `file:line`. The server
 * never sends the secret (at most four characters and a mask), and this never
 * tries to show more than it was sent.
 */

interface Props {
  isOpen:      boolean;
  onClose:     () => void;
  buildId:     string;
  publication: Publication | undefined;
  /** Called with the new state after a publish or unpublish. */
  onChanged:   (p: Publication) => void;
  defaultTitle: string;
}

const KIND_WORDS: Record<string, string> = {
  groq_key: 'Groq API key', openai_key: 'OpenAI key', stripe_key: 'Stripe key',
  aws_access_key: 'AWS access key', github_token: 'GitHub token',
  slack_token: 'Slack token', private_key: 'private key',
  env_file: '.env file', hardcoded_secret: 'hard-coded secret',
  secret_default: 'secret default value',
};

export function PublishModal({
  isOpen, onClose, buildId, publication, onChanged, defaultTitle,
}: Props) {
  const [title, setTitle] = useState('');
  const [description, setDescription] = useState('');
  const [ack, setAck] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [findings, setFindings] = useState<SecretFinding[]>([]);

  const dialogRef = useFocusTrap<HTMLDivElement>(isOpen, () => handleClose());

  // Seed the form each time the dialog opens: a republish starts from what
  // was published before.
  useEffect(() => {
    if (!isOpen) return;
    setTitle(publication?.title || defaultTitle);
    setDescription(publication?.description || '');
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isOpen]);

  useEffect(() => {
    if (!isOpen) return;
    const previous = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => { document.body.style.overflow = previous; };
  }, [isOpen]);

  const handleClose = () => {
    setAck(false);
    setError(null);
    setFindings([]);
    onClose();
  };

  const isPinnedHere = !!publication?.this_build_is_published;
  const canSubmit = !busy && title.trim().length > 0 && ack;

  const submit = async () => {
    if (!canSubmit) return;
    setBusy(true);
    setError(null);
    setFindings([]);
    try {
      const p = await api.publishBuild(buildId, {
        title: title.trim(), description: description.trim(),
        acknowledge_prompt_public: ack,
      });
      onChanged(p);
      handleClose();
    } catch (e) {
      if (e instanceof ApiError && e.code === 'secrets_found') {
        const list = (e.detail?.findings as SecretFinding[] | undefined) ?? [];
        setFindings(list);
        setError(String(e.detail?.message ?? 'This project contains what look like secrets.'));
      } else if (e instanceof ApiError && e.status === 409) {
        setError(e.code);
      } else {
        setError('The project could not be published. Try again in a moment.');
      }
    } finally {
      setBusy(false);
    }
  };

  const unpublish = async () => {
    setBusy(true);
    setError(null);
    try {
      onChanged(await api.unpublishBuild(buildId));
      handleClose();
    } catch {
      setError('The project could not be unpublished. Try again in a moment.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <AnimatePresence>
      {isOpen && (
      <motion.div
        className="modal-backdrop"
        onMouseDown={e => { if (e.target === e.currentTarget) handleClose(); }}
        variants={backdropIn}
        initial="hidden"
        animate="visible"
        exit="exit"
      >
      <motion.div
        ref={dialogRef}
        className="panel rebuild"
        role="dialog"
        aria-modal="true"
        aria-labelledby="publish-title"
        tabIndex={-1}
        variants={dialogIn}
        initial="hidden"
        animate="visible"
        exit="exit"
      >
        <header className="rebuild__head">
          <div className="rebuild__title-row">
            <Globe size={16} className="rebuild__title-icon" aria-hidden />
            <h2 id="publish-title" className="rebuild__title">
              {publication?.published ? 'Publish settings' : 'Publish to the gallery'}
            </h2>
          </div>
          <button className="btn btn-ghost btn-icon" onClick={handleClose}
                  aria-label="Close dialog" disabled={busy}>
            <X size={16} />
          </button>
        </header>

        <div className="rebuild__body publish__body">
          {publication?.published && (
            <p className="publish__state" role="status">
              {isPinnedHere
                ? 'This version is the one the gallery shows.'
                : 'The gallery shows a different version of this project. Publishing here moves it to this one.'}
            </p>
          )}

          <label className="publish__field">
            <span className="ulabel">Title</span>
            <input
              value={title}
              maxLength={120}
              onChange={e => setTitle(e.target.value)}
              disabled={busy}
            />
          </label>
          <label className="publish__field">
            <span className="ulabel">Description</span>
            <textarea
              value={description}
              maxLength={2000}
              rows={4}
              onChange={e => setDescription(e.target.value)}
              disabled={busy}
            />
          </label>

          <label className="publish__ack">
            <input type="checkbox" checked={ack} onChange={e => setAck(e.target.checked)}
                   disabled={busy} />
            <span>
              I understand the <strong>prompt becomes public</strong>, and anyone
              signed in can remix this project, which gives them a full copy of
              its code in their own account.
            </span>
          </label>

          {error && (
            <div className="publish__error" role="alert">
              <AlertTriangle size={14} aria-hidden />
              <div>
                <p>{error}</p>
                {findings.length > 0 && (
                  <ul className="publish__findings">
                    {findings.map((f, i) => (
                      <li key={`${f.where}:${f.line}:${i}`}>
                        <code>{f.where}:{f.line}</code>{' '}
                        {KIND_WORDS[f.kind] ?? f.kind}
                        {f.preview && <> <code className="publish__preview">{f.preview}</code></>}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>
          )}
        </div>

        <footer className="rebuild__foot">
          {publication?.published && (
            <button className="btn btn-ghost publish__unpublish" onClick={unpublish} disabled={busy}>
              <EyeOff size={14} /> Unpublish
            </button>
          )}
          <button className="btn btn-secondary" onClick={handleClose} disabled={busy}>
            Cancel
          </button>
          <button className="btn btn-primary" onClick={submit} disabled={!canSubmit}>
            {busy ? <><div className="spinner" /> Checking…</> : <><Globe size={14} /> Publish</>}
          </button>
        </footer>
      </motion.div>
      </motion.div>
      )}
    </AnimatePresence>
  );
}
