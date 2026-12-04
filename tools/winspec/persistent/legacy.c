/* Keep the existing export ABI for persistent session operations. */
#include "legacy_acquisition.h"
#include "long_exposure.h"
#define WsPippFrameV1 frozen_WsPippFrameV1
#if WS_LONG_EXPOSURE_PROTOCOL == 2
#include "gain_legacy_acquisition.c"
#else
#include "legacy_acquisition.c"
#endif
#undef WsPippFrameV1
#include "temperature_protocol.h"
BOOL ws_pipp_frame_rearm(ws_pipp_frame*);
BOOL ws_pipp_frame_quiescent(ws_pipp_frame*);
#if WS_TEMPERATURE_PROTOCOL
typedef struct temperature_query_scope {
 ws_control *control;
 DWORD started;
} temperature_query_scope;

static DWORD temperature_query(void*context,DWORD selector,DWORD*word){
 temperature_query_scope*scope=context;WORD value;
 /* The existing transport bounds each individual request. Also cap
    admission to the next request across the entire temperature read. */
 if(GetTickCount()-scope->started>=20000)return ERROR_TIMEOUT;
 if(selector!=0x42&&selector!=0x46)return ERROR_INVALID_PARAMETER;
 if(!ws_control_query(scope->control,(BYTE)selector,&value))return error();
 if(GetTickCount()-scope->started>=20000)return ERROR_TIMEOUT;
 if(selector==0x42&&value==0xffff)return ERROR_INVALID_DATA;
 *word=value;return 0;
}

static DWORD temperature_read(context*owner,ws_persistent_temperature*out){
 ws_pipp_frame_info info;ws_persistent_temperature reading;
 temperature_query_scope scope={owner->control,0};
 ws_temperature_io io={&scope,temperature_query};
 /* The helper admits this operation only after matching both pinned EEPROM
    images and the initialized type-10/chip-126 identity. The reviewed image
    uses 0.5 C/count, zero offset and mode 1; fresh statuses must agree. */
 static const ws_temperature_calibration calibration={0.5,0.0,1};
 DWORD e=binding.error?binding.error:ws_control_fault(owner->control);
 if(e)return e;
 if(!ws_pipp_frame_status(binding.frame,&info))return error();
 if(info.error)return info.error;
 if(!info.initialized||(info.attempt_started&&
    (!info.consumed||!info.stop.reply_valid||!info.stop.write_completed)))return ERROR_INVALID_STATE;
 if(!ws_pipp_frame_quiescent(binding.frame))return error();
 memset(&reading,0,sizeof(reading));
 scope.started=GetTickCount();
 e=ws_temperature_read(&io,&calibration,&reading.celsius,&reading.detail);
 if(e&&!(e==ERROR_NOT_READY&&reading.detail.locked&&reading.detail.status_valid&&
    ((!reading.detail.samples&&!reading.detail.after_valid)||
     (reading.detail.samples==11&&reading.detail.after_valid))))return e;
#if WS_SETPOINT_PROTOCOL
 /* The original stops at a locked first status and echoes its cached target.
    With a programmed target the ADC is worth reading there too: it shows the
    regulated value and any drift. Same eleven queries, same conversion, same
    half-degree rounding; the lock flag from the first status is retained. */
 if(e==ERROR_NOT_READY&&!reading.detail.samples&&!reading.detail.after_valid){
  DWORD i,word=0,sum=0,sample=0;
  if(!(reading.detail.before&4))return ERROR_INVALID_STATE;
  for(i=0;i<11&&!sample;i++){
   sample=temperature_query(&scope,0x46,&word);
   if(!sample){reading.detail.raw[reading.detail.samples++]=word;if(i)sum+=word&0xff;}
  }
  if(!sample)sample=temperature_query(&scope,0x42,&word);
  if(sample)return sample;
  reading.detail.after=word;reading.detail.after_valid=1;
  reading.celsius=(-50.0-(double)((sum+4)/10))/2.0;
 }
#endif
 /* The sampler reports locked before checking its mode. Check both
    available states independently, without using the setpoint echo. */
 if(!reading.detail.status_valid||!(reading.detail.before&4)||
    (reading.detail.after_valid&&!(reading.detail.after&4)))return ERROR_INVALID_STATE;
 if(!ws_pipp_frame_quiescent(binding.frame))return error();
 if(reading.detail.locked)reading.state=WS_TEMPERATURE_LOCKED;
 else if(reading.celsius>=-25.0||reading.celsius<=-152.0)reading.state=WS_TEMPERATURE_RANGE_ENDPOINT;
 else reading.state=WS_TEMPERATURE_UNLOCKED;
 *out=reading;return 0;
}
#endif
#if WS_LONG_EXPOSURE_PROTOCOL == 2
static BYTE *timer_port;
static ws_exposure_timer timer_words;
static BOOL timer_mantissa_pending,timer_acknowledged;

static DWORD timer_operation(BYTE*port,DWORD operation,DWORD a,DWORD b,DWORD c){
 DWORD e=0;
 binding_init();EnterCriticalSection(&binding_gate);
 if(!port||port!=binding.port||!binding.owner||!binding.frame||c){e=ERROR_INVALID_PARAMETER;goto done;}
 if(binding.error){e=binding.error;goto done;}
 if(operation==WS_PIPP_EXPOSURE_ARM){
  if(a||b){e=ERROR_INVALID_PARAMETER;goto done;}
  timer_port=port;timer_mantissa_pending=timer_acknowledged=FALSE;
  memset(&timer_words,0,sizeof(timer_words));
 }else{
  if(!a||b!=sizeof(timer_words)){e=ERROR_INVALID_PARAMETER;goto done;}
  if(timer_port!=port||timer_mantissa_pending||!timer_acknowledged||!ws_timer_quantum_100ns(&timer_words)){
   e=ERROR_INVALID_DATA;goto done;
  }
  *(ws_exposure_timer*)a=timer_words;
 }
done:LeaveCriticalSection(&binding_gate);SetLastError(e);return !e;
}

static void timer_output_acknowledged(BYTE*port,DWORD reg,DWORD value){
 EnterCriticalSection(&binding_gate);
 if(timer_port==port&&binding.port==port){
  if(reg==0x32){
   timer_words.mantissa=value;timer_mantissa_pending=TRUE;timer_acknowledged=FALSE;
  }else if(timer_mantissa_pending){
   timer_words.selector=value;timer_mantissa_pending=FALSE;timer_acknowledged=TRUE;
  }
 }
 LeaveCriticalSection(&binding_gate);
}
#endif
DWORD WINAPI WsPippFrameV1(BYTE*port,DWORD operation,DWORD a,DWORD b,DWORD c){
 DWORD e=0;BOOL ok=FALSE;context*owner;
#if WS_LONG_EXPOSURE_PROTOCOL == 2
 if(operation==WS_PIPP_EXPOSURE_ARM||operation==WS_PIPP_EXPOSURE_READ)
  return timer_operation(port,operation,a,b,c);
 if(operation==WS_PIPP_OUTPUT&&(a==0x32||a==0x34)){
  DWORD result=frozen_WsPippFrameV1(port,operation,a,b,c);
  e=GetLastError();
  if(!e)timer_output_acknowledged(port,a,b);
  SetLastError(e);return result;
 }
#endif
#if WS_SETPOINT_PROTOCOL
 if(operation==WS_PIPP_SETPOINT){
  ws_pipp_frame_info info;WORD value=WS_SETPOINT_COUNT,before=0,after=0;DWORD*status=(DWORD*)b;
  binding_init();EnterCriticalSection(&binding_gate);
  /* One fixed count, on an initialized idle session only. Ordinary register
     output of 0x46 stays denied by the frozen dispatcher. The count means
     -100 C only in thermal mode 1, so status bit 2 must be set before and
     after, as for the temperature read. b receives both status words. */
  if(!port||port!=binding.port||!binding.owner||!binding.frame||
     a!=WS_SETPOINT_COUNT||!status||c!=2*sizeof(DWORD)){e=ERROR_INVALID_PARAMETER;goto done;}
  status[0]=status[1]=0xffffffff;
  owner=binding.owner;EnterCriticalSection(&owner->transaction);
  e=binding.error?binding.error:ws_control_fault(owner->control);
  if(!e&&!ws_pipp_frame_status(binding.frame,&info))e=error();
  if(!e&&info.error)e=info.error;
  if(!e&&(!info.initialized||(info.attempt_started&&
     (!info.consumed||!info.stop.reply_valid||!info.stop.write_completed))))e=ERROR_INVALID_STATE;
  if(!e&&!ws_pipp_frame_quiescent(binding.frame))e=error();
  if(!e&&!ws_control_query(owner->control,0x42,&before))e=error();
  if(!e){status[0]=before;if(before==0xffff||!(before&4))e=ERROR_INVALID_STATE;}
  if(!e&&!ws_control_frame_output(owner->control,0x46,&value,1))e=error();
  if(!e&&!ws_control_query(owner->control,0x42,&after))e=error();
  if(!e){status[1]=after;if(after==0xffff||!(after&4))e=ERROR_INVALID_STATE;}
  LeaveCriticalSection(&owner->transaction);
  ok=!e;goto done;
 }
#endif
#if WS_TEMPERATURE_PROTOCOL
 if(operation!=WS_PIPP_TEMPERATURE&&operation!=12&&operation!=13)return frozen_WsPippFrameV1(port,operation,a,b,c);
#else
 if(operation!=12&&operation!=13)return frozen_WsPippFrameV1(port,operation,a,b,c);
#endif
 binding_init();EnterCriticalSection(&binding_gate);
#if WS_TEMPERATURE_PROTOCOL
 if(operation==WS_PIPP_TEMPERATURE){
  if(!port||port!=binding.port||!binding.owner||!binding.frame||
     !a||b!=sizeof(ws_persistent_temperature)||c){e=ERROR_INVALID_PARAMETER;goto done;}
  owner=binding.owner;EnterCriticalSection(&owner->transaction);
  e=temperature_read(owner,(ws_persistent_temperature*)a);
  LeaveCriticalSection(&owner->transaction);
  ok=!e;goto done;
 }
#endif
 if(!port||port!=binding.port||a||b||c){e=ERROR_INVALID_PARAMETER;goto done;}
 owner=binding.owner;EnterCriticalSection(&owner->transaction);
 if(operation==13){ok=ws_pipp_frame_quiescent(binding.frame);if(!ok)e=error();}
 else{e=binding.error?binding.error:ws_control_fault(owner->control);
  if(!e){ok=ws_pipp_frame_rearm(binding.frame);if(!ok)e=error();}}
 LeaveCriticalSection(&owner->transaction);
done:LeaveCriticalSection(&binding_gate);SetLastError(e);return ok;
}
