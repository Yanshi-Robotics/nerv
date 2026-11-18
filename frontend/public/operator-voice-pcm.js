// This worklet has no output signal. Audio stays local to the operator application.
class OperatorVoicePcm extends AudioWorkletProcessor {
  process(inputs) {
    const channel = inputs[0]?.[0];
    if (channel?.length) {
      const pcm = new Int16Array(channel.length);
      for (let i = 0; i < channel.length; i++) {
        const sample = Math.min(1, Math.max(-1, channel[i]));
        pcm[i] = Math.round(sample * (sample < 0 ? 32768 : 32767));
      }
      this.port.postMessage(pcm, [pcm.buffer]);
    }
    return true;
  }
}
registerProcessor("operator-voice-pcm", OperatorVoicePcm);
