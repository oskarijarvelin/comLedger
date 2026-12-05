import { useCallback, useEffect, useRef, useState } from 'react';

/**
 * Options mirror the subset of `useScribe` (ElevenLabs) callbacks the app uses,
 * so the page can switch between cloud and local transcription freely.
 */
export interface LocalScribeOptions {
  onConnect?: () => void;
  onDisconnect?: () => void;
  onError?: (error: Error) => void;
  onPartialTranscript?: (data: { text: string }) => void;
  onCommittedTranscriptWithTimestamps?: (data: { text: string }) => void;
}

export interface LocalConnectOptions {
  /** WebSocket URL of the local server, e.g. ws://localhost:8765 */
  serverUrl: string;
  microphone: {
    echoCancellation?: boolean;
    noiseSuppression?: boolean;
    deviceId?: string;
  };
}

const TARGET_SAMPLE_RATE = 16000;

/**
 * AudioWorklet that downsamples microphone audio to 16 kHz mono and posts
 * ~100 ms chunks of 16-bit PCM to the main thread. Inlined as a Blob URL so
 * no extra static file is needed.
 */
const WORKLET_SOURCE = `
class PcmDownsampler extends AudioWorkletProcessor {
  constructor() {
    super();
    this.ratio = sampleRate / ${TARGET_SAMPLE_RATE};
    this.pos = 0;
    this.chunk = new Int16Array(${TARGET_SAMPLE_RATE / 10});
    this.fill = 0;
  }
  process(inputs) {
    const input = inputs[0];
    if (!input || input.length === 0) return true;
    const channel = input[0];
    // Linear-interpolation resampling with box averaging over the ratio window.
    while (this.pos < channel.length) {
      const start = Math.floor(this.pos);
      const end = Math.min(channel.length, Math.floor(this.pos + this.ratio));
      let sum = 0;
      let n = 0;
      for (let i = start; i < Math.max(end, start + 1); i++) { sum += channel[i]; n++; }
      let s = sum / n;
      s = s < -1 ? -1 : s > 1 ? 1 : s;
      this.chunk[this.fill++] = s < 0 ? s * 0x8000 : s * 0x7fff;
      if (this.fill === this.chunk.length) {
        this.port.postMessage(this.chunk.buffer, [this.chunk.buffer]);
        this.chunk = new Int16Array(${TARGET_SAMPLE_RATE / 10});
        this.fill = 0;
      }
      this.pos += this.ratio;
    }
    this.pos -= channel.length;
    return true;
  }
}
registerProcessor('pcm-downsampler', PcmDownsampler);
`;

/**
 * Real-time transcription against the comLedger local server (local-server/).
 * Audio never leaves the machine: it goes from the microphone to a WebSocket
 * on localhost, where an MLX model transcribes it on the Apple GPU.
 */
export function useLocalScribe(options: LocalScribeOptions) {
  const [isConnected, setIsConnected] = useState(false);
  const [partialTranscript, setPartialTranscript] = useState('');

  // Keep the latest callbacks without re-creating connect/disconnect.
  const optionsRef = useRef(options);
  optionsRef.current = options;

  const wsRef = useRef<WebSocket | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const audioContextRef = useRef<AudioContext | null>(null);
  const nodeRef = useRef<AudioWorkletNode | null>(null);

  const stopAudio = useCallback(() => {
    nodeRef.current?.port.close();
    nodeRef.current?.disconnect();
    nodeRef.current = null;
    streamRef.current?.getTracks().forEach(track => track.stop());
    streamRef.current = null;
    audioContextRef.current?.close().catch(() => {});
    audioContextRef.current = null;
  }, []);

  const connect = useCallback(async ({ serverUrl, microphone }: LocalConnectOptions) => {
    if (wsRef.current) return;

    // 1. Open the WebSocket and wait for the server's "ready" message.
    const ws = new WebSocket(serverUrl);
    ws.binaryType = 'arraybuffer';
    wsRef.current = ws;

    await new Promise<void>((resolve, reject) => {
      const timeout = window.setTimeout(() => {
        reject(new Error(`Local server did not respond at ${serverUrl}`));
      }, 10000);
      ws.onmessage = event => {
        try {
          const msg = JSON.parse(event.data as string);
          if (msg.type === 'ready') {
            window.clearTimeout(timeout);
            resolve();
          }
        } catch {
          // ignore non-JSON
        }
      };
      ws.onerror = () => {
        window.clearTimeout(timeout);
        reject(new Error(`Cannot connect to local server at ${serverUrl}. Is it running?`));
      };
      ws.onclose = () => {
        window.clearTimeout(timeout);
        reject(new Error(`Local server closed the connection (${serverUrl})`));
      };
    }).catch(error => {
      wsRef.current = null;
      ws.close();
      throw error;
    });

    // 2. Route server messages to the callbacks.
    ws.onmessage = event => {
      let msg: { type?: string; text?: string; message?: string };
      try {
        msg = JSON.parse(event.data as string);
      } catch {
        return;
      }
      if (msg.type === 'partial') {
        const text = msg.text ?? '';
        setPartialTranscript(text);
        optionsRef.current.onPartialTranscript?.({ text });
      } else if (msg.type === 'committed') {
        const text = msg.text ?? '';
        setPartialTranscript('');
        optionsRef.current.onCommittedTranscriptWithTimestamps?.({ text });
      } else if (msg.type === 'error') {
        optionsRef.current.onError?.(new Error(msg.message || 'Local server error'));
      }
    };
    ws.onerror = null;
    ws.onclose = () => {
      wsRef.current = null;
      stopAudio();
      setIsConnected(false);
      setPartialTranscript('');
      optionsRef.current.onDisconnect?.();
    };

    // 3. Start the microphone and stream 16 kHz PCM to the server.
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: microphone.echoCancellation,
          noiseSuppression: microphone.noiseSuppression,
          ...(microphone.deviceId && { deviceId: { exact: microphone.deviceId } }),
        },
      });
      streamRef.current = stream;

      const audioContext = new AudioContext();
      audioContextRef.current = audioContext;
      const workletUrl = URL.createObjectURL(
        new Blob([WORKLET_SOURCE], { type: 'application/javascript' })
      );
      try {
        await audioContext.audioWorklet.addModule(workletUrl);
      } finally {
        URL.revokeObjectURL(workletUrl);
      }

      const source = audioContext.createMediaStreamSource(stream);
      const node = new AudioWorkletNode(audioContext, 'pcm-downsampler');
      node.port.onmessage = event => {
        if (ws.readyState === WebSocket.OPEN) ws.send(event.data as ArrayBuffer);
      };
      source.connect(node);
      nodeRef.current = node;
    } catch (error) {
      ws.onclose = null;
      ws.close();
      wsRef.current = null;
      stopAudio();
      throw error;
    }

    setIsConnected(true);
    optionsRef.current.onConnect?.();
  }, [stopAudio]);

  const disconnect = useCallback(() => {
    // Stop capturing at once, then let the server flush the last utterance;
    // the socket's onclose handler finishes the cleanup.
    stopAudio();
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'stop' }));
      // Safety net if the server never closes.
      window.setTimeout(() => ws.close(), 5000);
    } else {
      ws?.close();
    }
  }, [stopAudio]);

  // Clean up if the component unmounts mid-session.
  useEffect(() => () => {
    wsRef.current?.close();
    stopAudio();
  }, [stopAudio]);

  return { isConnected, partialTranscript, connect, disconnect };
}
