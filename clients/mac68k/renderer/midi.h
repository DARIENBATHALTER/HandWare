#ifndef HW_MIDI_H
#define HW_MIDI_H
#include <Types.h>
OSErr midiBegin(void);
void midiEvent(unsigned short dt, unsigned char note, unsigned char vel);
void midiFinish(void);
void midiVoice(short voice);
void midiStop(void);
Boolean midiPlaying(void);
Boolean midiLoading(void);
Boolean midiDone(void);
Boolean midiFailed(void);
unsigned long midiPosition(void);
void midiDuration(unsigned long ms);
#endif
