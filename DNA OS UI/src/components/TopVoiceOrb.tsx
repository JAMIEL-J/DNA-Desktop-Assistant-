import React, { useState } from 'react';
import { ThinkingOrb } from 'thinking-orbs';

export type OrbVoiceState =
  | 'working'
  | 'searching'
  | 'solving'
  | 'listening'
  | 'connecting'
  | 'weaving'
  | 'composing'
  | 'breathing'
  | 'shaping';

interface TopVoiceOrbProps {
  state: OrbVoiceState;
  transcript?: {
    text: string;
    type: 'stt' | 'tts';
    timestamp: string;
  } | null;
  paused?: boolean;
  onInterrupt?: () => void;
}

const STATE_LABELS: Record<OrbVoiceState, string> = {
  breathing: 'Idle',
  listening: 'Listening',
  working: 'Working',
  searching: 'Searching',
  solving: 'Solving',
  connecting: 'Connecting',
  weaving: 'Weaving',
  composing: 'Speaking',
  shaping: 'Shaping',
};

export const TopVoiceOrb: React.FC<TopVoiceOrbProps> = ({
  state,
  transcript,
  paused = false,
  onInterrupt,
}) => {
  const [expanded, setExpanded] = useState(false);
  const showTranscript = Boolean(transcript?.text) || expanded;

  return (
    <div className="fixed top-3 left-1/2 -translate-x-1/2 z-50 flex flex-col items-center pointer-events-none select-none">
      {/* Main circular / pill floating orb */}
      <button
        type="button"
        onClick={() => {
          if (state !== 'breathing' && onInterrupt) {
            onInterrupt();
          } else {
            setExpanded((prev) => !prev);
          }
        }}
        title={
          state !== 'breathing'
            ? `DNA is ${STATE_LABELS[state].toLowerCase()} — click to interrupt`
            : 'DNA Voice Orb — click to toggle transcript'
        }
        className="pointer-events-auto flex items-center gap-3 rounded-full bg-[#0A0A0E]/85 backdrop-blur-md border border-white/15 px-2.5 py-1.5 shadow-[0_8px_32px_rgba(0,0,0,0.55)] hover:border-[#B983FF]/60 transition-all duration-200"
      >
        <div className="flex items-center justify-center rounded-full shrink-0">
          <ThinkingOrb
            state={state}
            size={showTranscript ? 20 : 64}
            speed={1}
            dark={true}
            paused={paused}
          />
        </div>

        {showTranscript && (
          <div className="flex flex-col items-start max-w-md pr-2 text-left">
            <div className="flex items-center gap-2 text-[10px] font-bold uppercase tracking-wider">
              <span
                className={
                  state === 'listening' || transcript?.type === 'stt'
                    ? 'text-[#FF9F45]'
                    : state === 'composing' || transcript?.type === 'tts'
                      ? 'text-[#B983FF]'
                      : 'text-neutral-300'
                }
              >
                {STATE_LABELS[state]}
              </span>
              {transcript?.timestamp && (
                <span className="text-neutral-500 font-normal">
                  {transcript.timestamp}
                </span>
              )}
            </div>
            {transcript?.text && (
              <p className="text-xs text-[#F0F0F0] font-medium leading-snug line-clamp-2 whitespace-pre-wrap break-words">
                {transcript.text}
              </p>
            )}
          </div>
        )}
      </button>
    </div>
  );
};
