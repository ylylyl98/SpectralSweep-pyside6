/* One initialization, serialized requests, success-only rearm; never force exit. */
#include "long_exposure.h"
#if WS_LONG_EXPOSURE_PROTOCOL == 2
static unsigned long ws_exposure_us=100000;
static unsigned long ws_controller_gain=3;
static int ws_abort_on_owner_eof;
#define WS_EXPOSURE_JSON "%.3f"
#define WS_EXPOSURE_VALUE (ws_exposure_us/1000.0)
static unsigned long ws_capture_cancellation(void);
#else
static unsigned long ws_exposure_ms=100;
#define WS_EXPOSURE_JSON "%lu"
#define WS_EXPOSURE_VALUE ws_exposure_ms
#endif
#define main unused_frozen_entry
#include "persistent_physical_native.c"
#undef main
#if WS_LONG_EXPOSURE_PROTOCOL == 2
static char ws_cancel_path[MAX_PATH];
static BOOL ws_cancel_seen;

static unsigned long ws_capture_cancellation(void){
 WIN32_FILE_ATTRIBUTE_DATA data;
 DWORD error,available;
 if(GetFileAttributesExA(ws_cancel_path,GetFileExInfoStandard,&data)){
  if(data.dwFileAttributes&(FILE_ATTRIBUTE_DIRECTORY|FILE_ATTRIBUTE_REPARSE_POINT)||
     data.nFileSizeHigh||data.nFileSizeLow)return ERROR_INVALID_DATA;
  ws_cancel_seen=TRUE;return ERROR_OPERATION_ABORTED;
 }
 error=GetLastError();
 if(error!=ERROR_FILE_NOT_FOUND)return error;
 if(ws_abort_on_owner_eof&&!PeekNamedPipe(GetStdHandle(STD_INPUT_HANDLE),NULL,0,NULL,&available,NULL)){
  error=GetLastError();
  if(error==ERROR_BROKEN_PIPE){ws_cancel_seen=TRUE;return ERROR_OPERATION_ABORTED;}
  return error;
 }
 return 0;
}
#endif
#if WS_PORTABLE_BINDING
#include "portable_binding.h"
#if WS_LONG_EXPOSURE_PROTOCOL == 2
#define WS_READY_CAPACITY 1536
#else
#define WS_READY_CAPACITY 1024
#endif
#else
#define WS_READY_CAPACITY 512
#endif
#include "raw_data_tap.h"
#include "temperature_protocol.h"
BOOL ws_raw_tap_rearm(BOOL,BOOL,BOOL);
static BOOL uuid_valid(const char*s){DWORD i;if(strlen(s)!=36)return FALSE;for(i=0;i<36;i++){
 if(i==8||i==13||i==18||i==23){if(s[i]!='-')return FALSE;}
 else if(!((s[i]>='0'&&s[i]<='9')||(s[i]>='a'&&s[i]<='f')))return FALSE;}return TRUE;}
static BOOL receipt(physical*p,const char*name,const char*text){
 char temporary[80],source[MAX_PATH],target[MAX_PATH];
 sprintf(temporary,"%s.partial",name);
 if(!save_bytes(p,temporary,(const BYTE*)text,(DWORD)strlen(text)))return FALSE;
 sprintf(source,"%s\\%s",p->output_dir,temporary);sprintf(target,"%s\\%s",p->output_dir,name);
 return MoveFileExA(source,target,MOVEFILE_WRITE_THROUGH);
}
#if WS_SETPOINT_PROTOCOL
/* WinSpec programs the cooling target at every startup; without it the
 * controller regulates at its power-on value. Send the one audited write and
 * log the original setter's other inputs so the first live run can be compared
 * with its secondary branches (contrman CA25B, CA314, 6F5C). */
static BOOL setpoint_apply(physical*p){
 BYTE*cfg,*head;DWORD e,status[2]={0xffffffff,0xffffffff};BOOL sent;
 if(p->native_fault)return failure(p->native_fault);
 if(!p->control_ready||!p->detector_fresh||!p->port||!p->object||p->started)return failure(ERROR_INVALID_STATE);
 cfg=(void*)FIELD(p->object,0x67c);
 if(!cfg||IsBadReadPtr(cfg,0x448))return failure(ERROR_INVALID_DATA);
 head=(void*)FIELD(cfg,0x48);
 log_line(p,"setpoint_cached_count_before",FIELD(cfg,0x440),0);
 log_line(p,"setpoint_cached_centidegrees_before",(DWORD)(long)(*(double*)(cfg+0x438)*100.0),0);
 log_line(p,"setpoint_object_flags_7070",FIELD(p->object,0x7070),0);
 log_line(p,"setpoint_object_6e24",FIELD(p->object,0x6e24),0);
 if(head&&IsBadReadPtr(head,0x20)){log_line(p,"setpoint_secondary_head_unreadable",0,ERROR_INVALID_DATA);return failure(ERROR_INVALID_DATA);}
 log_line(p,"setpoint_secondary_head_flag",head?FIELD(head,0x1c):0,head?0:ERROR_NOT_FOUND);
 /* Fail closed wherever the original setter would have done more or
    something else: the forced -50 C branch, its preparatory call, or the
    second 0xe0/0xe2 write sequence. Only the plain path is implemented. */
 if(((FIELD(p->object,0x7070)&8)&&(short)FIELD(cfg,0xec)==3)||FIELD(p->object,0x6e24)==0x12||
    (head&&FIELD(head,0x1c))){
  log_line(p,"setpoint_unsupported_vendor_branch",0,ERROR_NOT_SUPPORTED);return failure(ERROR_NOT_SUPPORTED);
 }
#if WS_INJECTED_TRANSPORT
 if(injected_mode==35){
  /* A neighbouring count or a missing status buffer is refused before any
     transaction; the session stays usable and then programs the target. The
     fake transport ends the process on any 0x46 write but the one. */
  SetLastError(0);
  if(p->dispatch(p->port,WS_PIPP_SETPOINT,WS_SETPOINT_COUNT-1,(DWORD)status,sizeof(status))||
     GetLastError()!=ERROR_INVALID_PARAMETER)return failure(ERROR_INVALID_FUNCTION);
  SetLastError(0);
  if(p->dispatch(p->port,WS_PIPP_SETPOINT,WS_SETPOINT_COUNT,0,0)||
     GetLastError()!=ERROR_INVALID_PARAMETER)return failure(ERROR_INVALID_FUNCTION);
  log_line(p,"setpoint_rejections_verified",2,0);
 }
 if(injected_mode==36){
  /* Ordinary register output of 0x46 stays denied, and the frozen dispatcher
     latches that as the session's first error: nothing is written afterwards. */
  SetLastError(0);p->dispatch(p->port,WS_PIPP_OUTPUT,0x46,WS_SETPOINT_COUNT,0);
  if(GetLastError()!=ERROR_ACCESS_DENIED)return failure(ERROR_INVALID_FUNCTION);
  log_line(p,"setpoint_plain_output_denied",0x46,ERROR_ACCESS_DENIED);
 }
#endif
 SetLastError(0);
 sent=p->dispatch(p->port,WS_PIPP_SETPOINT,WS_SETPOINT_COUNT,(DWORD)status,sizeof(status))!=0;e=GetLastError();
 log_line(p,"setpoint_status_before",status[0],0);log_line(p,"setpoint_status_after",status[1],0);
 if(!sent){
  if(!e)e=ERROR_WRITE_FAULT;
  log_line(p,"setpoint_write_failed",WS_SETPOINT_COUNT,e);return failure(e);
 }
 log_line(p,"setpoint_written_count",WS_SETPOINT_COUNT,0);
 return info_ok(p,"setpoint_transport_status");
}
#endif
#if WS_TEMPERATURE_PROTOCOL
static BOOL temperature_one(physical*p,const char*root,const char*session,const char*id){
 ws_persistent_temperature reading;const char*state;
 char name[64],target[MAX_PATH],text[750],actual[32]="null",after[16]="null",*next;
 DWORD i;
 if(p->native_fault)return failure(p->native_fault);
 if(!p->control_ready||!p->detector_fresh||!p->port||(p->started&&!p->stopped))
  return failure(ERROR_INVALID_STATE);
 sprintf(name,"temperature-%s.json",id);sprintf(target,"%s\\%s",root,name);
 if(GetFileAttributesA(target)!=INVALID_FILE_ATTRIBUTES)return failure(ERROR_ALREADY_EXISTS);
 if(GetLastError()!=ERROR_FILE_NOT_FOUND)return FALSE;
#if WS_INJECTED_TRANSPORT
 {
  NoArg arm=(NoArg)GetProcAddress(p->usb,"WsOfflineTemperatureArmV1");
  if(!arm||!arm())return FALSE;
 }
#endif
 if(!p->dispatch(p->port,WS_PIPP_TEMPERATURE,(DWORD)&reading,sizeof(reading),0))return FALSE;
 if(!reading.detail.status_valid||
    (reading.detail.after_valid?reading.detail.samples!=11:
     reading.detail.samples||reading.state!=WS_TEMPERATURE_LOCKED))return failure(ERROR_INVALID_DATA);
 switch(reading.state){
 case WS_TEMPERATURE_LOCKED:state="locked";
#if WS_SETPOINT_PROTOCOL
  /* Locked at the first status: this build sampled the ADC anyway. */
  if(!(reading.detail.before&1)&&reading.detail.samples==11)sprintf(actual,"%.2f",reading.celsius);
#endif
  break;
 case WS_TEMPERATURE_RANGE_ENDPOINT:state="range_endpoint";break;
 case WS_TEMPERATURE_UNLOCKED:state="unlocked";sprintf(actual,"%.2f",reading.celsius);break;
 default:return failure(ERROR_INVALID_DATA);
 }
 if(reading.detail.after_valid)sprintf(after,"%lu",reading.detail.after);
 next=text+sprintf(text,"{\"temperature_protocol\":1,\"session_id\":\"%s\",\"request_id\":\"%s\",\"state\":\"%s\",\"temperature_c\":%s,\"status_before\":%lu,\"status_after\":%s,\"raw_words\":[",
   session,id,state,actual,reading.detail.before,after);
 for(i=0;i<reading.detail.samples;i++)next+=sprintf(next,i?",%lu":"%lu",reading.detail.raw[i]);
 strcpy(next,"]}\n");strcpy(p->output_dir,root);
 return receipt(p,name,text);
}
#endif
/* stdin is the owning Python pipe. EOF means orderly close, never reset. */
static int command_line(char*out,DWORD capacity){
 HANDLE input=GetStdHandle(STD_INPUT_HANDLE);DWORD start=GetTickCount(),available,n,i=0;char c;
 for(;;){
  if(!PeekNamedPipe(input,NULL,0,NULL,&available,NULL))return GetLastError()==ERROR_BROKEN_PIPE&&!i?0:-1;
  if(!available){if(i&&GetTickCount()-start>=30000)return -1;Sleep(5);continue;}
  if(!ReadFile(input,&c,1,&n,NULL))return GetLastError()==ERROR_BROKEN_PIPE&&!i?0:-1;
  if(!n)return i?-1:0;
  if(!c)return -1;
  if(!i)start=GetTickCount();
  if(c=='\n'){if(i&&out[i-1]=='\r')i--;out[i]=0;return 1;}
  if(i+1>=capacity)return -1;out[i++]=c;
 }
}
static BOOL capture_one(physical*p,lifecycle*l,const char*root,const char*session,DWORD seq,const char*id){
 char text[1500];DWORD stage,i;ws_raw_tap_info tap;
#if WS_LONG_EXPOSURE_PROTOCOL == 2
 sprintf(ws_cancel_path,"%s\\cancel-%s.request",root,id);
 ws_cancel_seen=FALSE;
#endif
 sprintf(p->output_dir,"%s\\frame-%06lu",root,seq);
 if(!CreateDirectoryA(p->output_dir,NULL))return FALSE;
 p->captured=p->started=p->stopped=FALSE;memset(p->image,0xa5,1024);memset(p->snapshot,0,1024);
 l->capture_valid=l->saved=l->drained=FALSE;
 log_line(p,"request_sequence",seq,0);
 if(p->native_fault)return failure(p->native_fault);
 for(stage=START;stage<=CAPTURE;stage++){
  SetLastError(0);if(!native_step(l,stage)){remember(l,stage);break;}
  if(stage==CAPTURE)l->capture_valid=TRUE;
 }
 SetLastError(0);if(!native_step(l,STOP))remember(l,STOP);
 SetLastError(0);if(!native_step(l,DRAIN)){remember(l,DRAIN);park(p,"retained_frame_drain");}l->drained=TRUE;
#if WS_LONG_EXPOSURE_PROTOCOL == 2
 if(ws_cancel_seen&&l->first_error==ERROR_OPERATION_ABORTED&&p->info.drained&&
    p->info.data.request_worker_joined&&p->info.data.delivery_worker_joined&&
    p->info.stop.reply_valid&&p->info.stop.write_completed){
  sprintf(text,"{\"long_exposure_protocol\":2,\"session_id\":\"%s\",\"request_id\":\"%s\",\"sequence\":%lu,"
          "\"error\":995,\"drained\":true,\"stop_reply_valid\":true,\"stop_write_completed\":true,"
          "\"request_worker_joined\":true,\"delivery_worker_joined\":true}\n",session,id,seq);
  if(!receipt(p,"cancelled.json",text))l->first_error=last_error();
 }
#endif
 if(l->first_error)return FALSE;
 if(!p->info.data.request_worker_joined||!p->info.data.delivery_worker_joined||!p->info.stop.reply_valid||!p->info.stop.write_completed)return failure(ERROR_IO_INCOMPLETE);
 if(!ws_raw_tap_status(&tap)||!tap.valid||tap.in_flight||tap.diagnostic_error||!tap.terminal||tap.terminal_error||
    tap.terminal_bytes!=1024||tap.data_reads!=1||tap.copies!=1||tap.matched_results!=1)return failure(ERROR_INVALID_DATA);
 for(i=0;i<1024;i++)if(tap.bytes[i]!=p->snapshot[i])return failure(ERROR_INVALID_DATA);
 if(!native_step(l,SAVE)||!save_bytes(p,"data82-transport.bin",tap.bytes,1024))return FALSE;l->saved=TRUE;
#if WS_INJECTED_TRANSPORT
 if(injected_mode==23)p->native_fault=ERROR_WRITE_FAULT; /* Offline late-log failure injection. */
#endif
 if(p->native_fault)return failure(p->native_fault);
 sprintf(text,"{\"protocol\":1,\"recipe_protocol\":1,\"session_id\":\"%s\",\"request_id\":\"%s\",\"sequence\":%lu,\"exposure_ms\":" WS_EXPOSURE_JSON ",\"exposure_readback_verified\":true,\"native_frame_count\":1,\"bytes\":1024,\"data_reads\":1,\"copies\":1,\"matched_results\":1,\"drained\":true,\"request_worker_joined\":true,\"delivery_worker_joined\":true,\"stop_reply_valid\":true,\"stop_write_completed\":true,\"transport_equal\":true,\"error\":0,\"log_segment\":%lu,\"session_elapsed_ms\":%.3f}\n",session,id,seq,WS_EXPOSURE_VALUE,persistent_log.segment,milliseconds(p));
#if WS_LONG_EXPOSURE_PROTOCOL == 1
 sprintf(text+strlen(text)-2,",\"long_exposure_protocol\":1,\"exposure_readback_us\":%lu,\"start_to_publication_ms\":%.3f}\n",
         p->exposure_readback_us,p->start_to_publication_ms);
#elif WS_LONG_EXPOSURE_PROTOCOL == 2
 sprintf(text+strlen(text)-2,",\"start_to_publication_ms\":%.3f}\n",p->start_to_publication_ms);
 exposure_receipt(text,p);
 gain_receipt(text,p);
#endif
 return receipt(p,"frame.json",text);
}
static int session_main(const char*directory,const char*output,const char*session,DWORD log_limit){
 physical*p=calloc(1,sizeof(*p));lifecycle*l=calloc(1,sizeof(*l));char path[MAX_PATH],root[MAX_PATH],line[96],id[64],extra[2],text[WS_READY_CAPACITY];
 DWORD i,n,seq=0,requested=0,result=0;BOOL setup=FALSE,attached=FALSE;int input;
 HMODULE observer=NULL;ws_raw_tap_info tap;
#if WS_PORTABLE_BINDING
 char binding_json[512];
 if(!ws_bound_json(binding_json,sizeof(binding_json)))return 64;
#endif
 if(!p||!l||!uuid_valid(session))return 64;
 active=p;l->ctx=p;l->step=native_step;QueryPerformanceFrequency(&p->frequency);QueryPerformanceCounter(&p->epoch);
 p->startup_mutex=CreateMutexA(NULL,TRUE,"Local\\Codex.WinSpec.Recognition.Startup.v1");
 if(!p->startup_mutex||GetLastError()==ERROR_ALREADY_EXISTS)return 1;
 n=GetFullPathNameA(output,MAX_PATH,root,NULL);
 if(!n||n>=MAX_PATH||lstrcmpiA(root,output)||strlen(root)>MAX_PATH-100||!CreateDirectoryA(root,NULL))return 64;
 strcpy(p->output_dir,root);
 if(!pl_open(root,session,log_limit))return 1;
 p->log=persistent_log.handle;
 setup=runtime_setup(p,directory);
 if(setup){
#if WS_INJECTED_TRANSPORT
  observer=p->usb;
#else
  n=GetSystemDirectoryA(path,MAX_PATH);if(!n||n>MAX_PATH-20)setup=FALSE;
  else{strcat(path,"\\winusb.dll");observer=LoadLibraryExA(path,NULL,LOAD_WITH_ALTERED_SEARCH_PATH);if(!observer||!same_module(observer,path))setup=FALSE;}
#endif
  if(setup){setup=ws_raw_tap_install(p->usb,observer);if(ws_raw_tap_status(&tap))attached=tap.installed;}
 }
 if(setup)for(i=IDENTITY;i<=CONFIGURE;i++){SetLastError(0);if(!native_step(l,i)){remember(l,i);setup=FALSE;break;}}
 if(!setup&&!l->first_error){l->first_error=last_error();l->failed_stage=99;}
#if WS_SETPOINT_PROTOCOL
 if(setup&&!setpoint_apply(p)){l->first_error=last_error();l->failed_stage=98;setup=FALSE;}
#endif
 if(setup){
  sprintf(text,"{\"protocol\":1,\"recipe_protocol\":1,\"session_id\":\"%s\",\"initialized\":true,\"exposure_ms\":" WS_EXPOSURE_JSON ",\"exposure_readback_verified\":true,\"log_protocol\":1,\"rotation_bytes\":%lu}\n",session,WS_EXPOSURE_VALUE,log_limit);
#if WS_PORTABLE_BINDING
  sprintf(text+strlen(text)-2,",\"binding_protocol\":1,\"device_instance\":%s}\n",binding_json);
#endif
#if WS_TEMPERATURE_PROTOCOL
  sprintf(text+strlen(text)-2,",\"temperature_protocol\":1}\n");
#endif
#if WS_SETPOINT_PROTOCOL
  sprintf(text+strlen(text)-2,",\"setpoint_protocol\":1,\"setpoint_count\":%d,\"setpoint_c\":%.1f}\n",
          WS_SETPOINT_COUNT,WS_SETPOINT_CELSIUS);
#endif
#if WS_LONG_EXPOSURE_PROTOCOL == 1
  sprintf(text+strlen(text)-2,",\"long_exposure_protocol\":1,\"exposure_min_ms\":%lu,\"exposure_max_ms\":%lu,\"exposure_readback_us\":%lu}\n",
          WS_EXPOSURE_MIN_MS,WS_EXPOSURE_MAX_MS,p->exposure_readback_us);
#elif WS_LONG_EXPOSURE_PROTOCOL == 2
  sprintf(text+strlen(text)-2,",\"exposure_min_us\":%lu,\"exposure_max_us\":%lu,\"exposure_step_us\":1}\n",
          WS_EXPOSURE_MIN_US,WS_EXPOSURE_MAX_US);
  exposure_receipt(text,p);
  gain_receipt(text,p);
#endif
  setup=receipt(p,"ready.json",text);if(!setup)l->first_error=last_error();
 }
 while(setup){
  input=command_line(line,sizeof(line));if(!input)break;
  if(input<0){l->first_error=ERROR_INVALID_DATA;break;}
  if(!strcmp(line,"Q"))break;
#if WS_TEMPERATURE_PROTOCOL
  if(line[0]=='T'&&line[1]==' '&&uuid_valid(line+2)){
   if(!temperature_one(p,root,session,line+2)){l->first_error=last_error();break;}
   continue;
  }
#endif
  if(sscanf(line,"C %lu %63s %1s",&requested,id,extra)!=2||requested!=seq+1||!uuid_valid(id)||requested>999999){l->first_error=ERROR_INVALID_DATA;break;}
  if(!pl_rotate(seq)){l->first_error=last_error();break;}
  p->log=persistent_log.handle;
  if(seq){
   if(!p->dispatch(p->port,12,0,0,0)||!ws_raw_tap_rearm(TRUE,TRUE,TRUE)){l->first_error=last_error();break;}
   log_line(p,"session_rearmed",seq,0);
  }
  if(!capture_one(p,l,root,session,requested,id)){if(!l->first_error)l->first_error=last_error();break;}
  seq=requested;
 }
 /* Close admission by leaving the command loop, then apply existing barriers. */
 SetLastError(0);if(!native_step(l,STOP))remember(l,STOP);
 SetLastError(0);if(!native_step(l,DRAIN)){remember(l,DRAIN);park(p,"retained_session_drain");}l->drained=TRUE;
 if(attached){
  if(!ws_raw_tap_status(&tap))park(p,"retained_observer_status");
  /* Failed prepare may already have destroyed its request and left no frame
     history. Query the actual binding barrier rather than inventing history. */
  if(tap.accepted&&(!p->port||!p->dispatch(p->port,13,0,0,0)))park(p,"retained_binding_workers");
  if(!ws_raw_tap_detach(TRUE,TRUE,TRUE))park(p,"retained_observer_detach");
 }
 SetLastError(0);if(!native_step(l,DESTROY)){remember(l,DESTROY);park(p,"retained_native_destroy");}l->destroyed=TRUE;
 if(p->controller&&!FreeLibrary(p->controller))park(p,"retained_controller_module");
 if(p->usb&&!FreeLibrary(p->usb))park(p,"retained_usb_module");
#if !WS_INJECTED_TRANSPORT
 if(observer&&!FreeLibrary(observer))park(p,"retained_observer_module");
#endif
 for(i=0;i<WS_PIN_COUNT;i++)if(p->pins[i])CloseHandle(p->pins[i]);
 strcpy(p->output_dir,root);result=l->first_error?1:0;
 log_line(p,"safe_process_exit",result,l->first_error);
 if(!pl_finish(seq,l->first_error)&&!l->first_error)l->first_error=last_error();p->log=NULL;result=l->first_error?1:0;
 sprintf(text,"{\"protocol\":1,\"session_id\":\"%s\",\"cleanup_verified\":true,\"completed_frames\":%lu,\"error\":%lu,\"log_segment\":%lu}\n",session,seq,l->first_error,persistent_log.segment);
 if(!receipt(p,"closed.json",text))result=1;
 ReleaseMutex(p->startup_mutex);CloseHandle(p->startup_mutex);
 free(p);free(l);active=NULL;return result;
}
static BOOL parse_exposure(const char*s){
#if WS_LONG_EXPOSURE_PROTOCOL == 2
 DWORD value=0,digit;
 if(!s||*s<'1'||*s>'9')return FALSE;
 for(;*s;s++){
  if(*s<'0'||*s>'9')return FALSE;
  digit=(DWORD)(*s-'0');
  if(value>(WS_EXPOSURE_MAX_US-digit)/10)return FALSE;
  value=value*10+digit;
 }
 if(value<WS_EXPOSURE_MIN_US)return FALSE;
 ws_exposure_us=value;return TRUE;
#else
 DWORD value=0,i;if(!s||!*s)return FALSE;
 for(i=0;s[i];i++){if(s[i]<'0'||s[i]>'9'||i>=4)return FALSE;value=value*10+(s[i]-'0');}
 if(value<WS_EXPOSURE_MIN_MS||value>WS_EXPOSURE_MAX_MS)return FALSE;ws_exposure_ms=value;return TRUE;
#endif
}
#if WS_LONG_EXPOSURE_PROTOCOL == 2
static BOOL parse_gain(const char*s){
 if(!s||(s[0]!='1'&&s[0]!='3')||s[1])return FALSE;
 ws_controller_gain=(unsigned long)(s[0]-'0');ws_abort_on_owner_eof=TRUE;return TRUE;
}
#endif
int main(int argc,char**argv){
#if WS_INJECTED_TRANSPORT
#if WS_LONG_EXPOSURE_PROTOCOL == 2
 if(argc==9&&!strcmp(argv[1],"--offline-recipe-us-session")){if(!parse_exposure(argv[6])||!parse_gain(argv[7]))return 64;injected_mode=(DWORD)strtoul(argv[8],NULL,10);return session_main(argv[2],argv[3],argv[4],(DWORD)strtoul(argv[5],NULL,10));}
#else
 if(argc==8&&!strcmp(argv[1],"--offline-recipe-session")){if(!parse_exposure(argv[6]))return 64;injected_mode=(DWORD)strtoul(argv[7],NULL,10);return session_main(argv[2],argv[3],argv[4],(DWORD)strtoul(argv[5],NULL,10));}
#endif
 if((argc==6||argc==7)&&!strcmp(argv[1],"--offline-session")){injected_mode=(DWORD)strtoul(argv[argc-1],NULL,10);return session_main(argv[2],argv[3],argv[4],argc==7?(DWORD)strtoul(argv[5],NULL,10):67108864);}
#else
#if WS_LONG_EXPOSURE_PROTOCOL == 2
 if(argc==8&&!strcmp(argv[1],"--recipe-us-session")){if(!parse_exposure(argv[6])||!parse_gain(argv[7]))return 64;return session_main(argv[2],argv[3],argv[4],(DWORD)strtoul(argv[5],NULL,10));}
#else
 if(argc==7&&!strcmp(argv[1],"--recipe-session")){if(!parse_exposure(argv[6]))return 64;return session_main(argv[2],argv[3],argv[4],(DWORD)strtoul(argv[5],NULL,10));}
#endif
 if((argc==5||argc==6)&&!strcmp(argv[1],"--session"))return session_main(argv[2],argv[3],argv[4],argc==6?(DWORD)strtoul(argv[5],NULL,10):67108864);
#endif
 return 64;
}
