import { useEffect } from 'react';
import { AnimatePresence, motion } from 'framer-motion';
import { X, Info, Send, Pencil } from 'lucide-react';
import { dialogIn, backdropIn } from '../../lib/motion';
import { useFocusTrap } from '../../hooks/useFocusTrap';
import type { Preflight } from '../../api/client';
import './RebuildModal.css';
import './PreflightModal.css';

/**
 * PreflightModal — what the builder can and cannot do with this idea, said
 * BEFORE any tokens are spent (Phase 27.2).
 *
 * It never refuses: "Build anyway" always builds (user decision, 2026-09-19).
 * It exists because 11 "React" requests silently came back as plain HTML, and
 * a Streamlit app used to finish as Verified with nothing having run it.
 */

interface Props {
  isOpen:    boolean;
  preflight: Preflight | null;
  /** Build it as described in the label. */
  onBuild:   () => void;
  /** Close and go back to editing the idea. */
  onEdit:    () => void;
}

export function PreflightModal({ isOpen, preflight, onBuild, onEdit }: Props) {
  const dialogRef = useFocusTrap<HTMLDivElement>(isOpen, () => onEdit());

  useEffect(() => {
    if (!isOpen) return;
    const previous = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => { document.body.style.overflow = previous; };
  }, [isOpen]);

  const unverifiable = preflight?.verifiable === false;

  return (
    <AnimatePresence>
      {isOpen && preflight && (
      <motion.div
        className="modal-backdrop"
        onMouseDown={e => { if (e.target === e.currentTarget) onEdit(); }}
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
        aria-labelledby="preflight-title"
        aria-describedby="preflight-reason"
        tabIndex={-1}
        variants={dialogIn}
        initial="hidden"
        animate="visible"
        exit="exit"
      >
        <header className="rebuild__head">
          <div className="rebuild__title-row">
            <Info size={16} className="rebuild__title-icon" aria-hidden />
            <h2 id="preflight-title" className="rebuild__title">
              Before you build
            </h2>
          </div>
          <button className="btn btn-ghost btn-icon" onClick={onEdit}
                  aria-label="Close dialog">
            <X size={16} />
          </button>
        </header>

        <div className="rebuild__body preflight__body">
          <p id="preflight-reason" className="preflight__reason">{preflight.reason}</p>
          {preflight.substituted && (
            <p className="preflight__fact">
              <span className="ulabel">Will be built as</span>
              <span>{preflight.will_build_as}</span>
            </p>
          )}
          {unverifiable && (
            <p className="preflight__fact">
              <span className="ulabel">Verified badge</span>
              <span>Not expected: nothing can run this kind of app automatically.</span>
            </p>
          )}
        </div>

        <footer className="rebuild__foot">
          <button className="btn btn-secondary" onClick={onEdit}>
            <Pencil size={14} /> Edit idea
          </button>
          <button className="btn btn-primary" onClick={onBuild} id="preflight-build-btn">
            <Send size={14} /> Build anyway
          </button>
        </footer>
      </motion.div>
      </motion.div>
      )}
    </AnimatePresence>
  );
}
