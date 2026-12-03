"""Add the two enumerated gain settings to the pinned OMA V USB configuration."""
import json
import uuid


def _replace(source, marker, replacement):
    if source.count(marker) != 1:
        raise ValueError(f'Expected exactly one frozen gain marker: {marker}')
    return source.replace(marker, replacement)


def gain_smart_head_source(source):
    source = _replace(source, 'DWORD ws_smart_head_scalar(ws_smart_head *s,DWORD value)',
                      'static DWORD gain_head_scalar(ws_smart_head *s,DWORD value,DWORD expected_word)')
    return _replace(source, '0x0088UL>>', 'expected_word>>')


def gain_legacy_source(source):
    source = _replace(source, '#include "smart_head.c"',
                      '#include "gain_protocol.h"\n#include "gain_smart_head.c"')
    source = _replace(source, 'ws_smart_head head;} native_binding;',
                      'ws_smart_head head;DWORD gain_expected_word,gain_ack_word,gain_ack_bits;} native_binding;')
    source = _replace(source, 'case WS_PIPP_INITIALIZE:', '''case WS_PIPP_GAIN_ARM:
   if(!ws_gain_word(a)||b||c||binding.head.cursor||binding.gain_expected_word){e=ERROR_INVALID_PARAMETER;break;}
   binding.gain_expected_word=ws_gain_word(a);ok=TRUE;result=1;break;
 case WS_PIPP_GAIN_READ:
   if(!a||b!=sizeof(DWORD)||c){e=ERROR_INVALID_PARAMETER;break;}
   if(!ws_smart_head_complete(&binding.head)||binding.gain_ack_bits!=16||
      binding.gain_ack_word!=binding.gain_expected_word){e=ERROR_INVALID_DATA;break;}
   *(DWORD*)a=binding.gain_ack_word;ok=TRUE;result=1;break;
 case WS_PIPP_INITIALIZE:''')
    source = _replace(source, 'e=ws_smart_head_scalar(&binding.head,b);',
                      '''if(!binding.gain_expected_word){e=ERROR_INVALID_STATE;break;}
     e=gain_head_scalar(&binding.head,b,binding.gain_expected_word);''')
    return _replace(source, 'else if(binding.error)e=binding.error;', '''else if(binding.error)e=binding.error;
     /* The first 16-bit word uses three clock phases per bit. At this point
        the strict grammar advanced and the control-OUT transfer succeeded. */
     else if(binding.head.cursor>=5 && binding.head.cursor<=50 && (binding.head.cursor-5)%3==0){
       binding.gain_ack_word=(binding.gain_ack_word<<1)|(b&1);
       binding.gain_ack_bits++;
     }''')


def gain_native_source(source):
    source = _replace(source, 'DWORD exposure_readback_us;',
                      'DWORD exposure_readback_us,controller_gain_readback,analog_gain_readback,smart_head_gain_word;')
    source = _replace(source, 'static BOOL read_exposure(', r'''
#include "gain_protocol.h"
static BOOL read_gain(physical*p,const char*phase){
 Three get=(Three)GetProcAddress(p->controller,"_Trenton_GetLongParam@12");
 if(!get||get(p->object,0x5e,(DWORD)&p->controller_gain_readback)!=1||
    get(p->object,0xdc,(DWORD)&p->analog_gain_readback)!=1)return failure(ERROR_INVALID_DATA);
 log_line(p,phase,p->controller_gain_readback,0);
 log_line(p,"analog_gain_readback",p->analog_gain_readback,0);
 if(p->controller_gain_readback!=ws_controller_gain||p->analog_gain_readback!=ws_controller_gain)
   return failure(ERROR_INVALID_DATA);
 return TRUE;
}

static void gain_receipt(char*text,physical*p){
 sprintf(text+strlen(text)-2,",\"gain_protocol\":1,\"controller_gain\":%lu,\"controller_gain_readback\":%lu,"
    "\"analog_gain_readback\":%lu,\"smart_head_gain_word\":%lu,\"controller_gain_verified\":true}\n",
    ws_controller_gain,p->controller_gain_readback,p->analog_gain_readback,p->smart_head_gain_word);
}

static BOOL read_exposure(''')
    marker = 'if(!p->dispatch(p->port,WS_PIPP_EXPOSURE_ARM,0,0,0))return FALSE;'
    source = _replace(source, marker, '''if(!p->dispatch(p->port,WS_PIPP_GAIN_ARM,ws_controller_gain,0,0)||
      !p->original_enum||p->original_enum(p->object,0x5e,ws_controller_gain)!=1||
      !read_gain(p,"gain_after_set"))return FALSE;
   ''' + marker)
    marker = 'log_line(p,"smart_head_configured",result,j);if(result!=1||j)return failure(j?j:ERROR_INVALID_STATE);'
    return _replace(source, marker, marker + '''
   if(!read_gain(p,"gain_after_init")||
      !p->dispatch(p->port,WS_PIPP_GAIN_READ,(DWORD)&p->smart_head_gain_word,sizeof(DWORD),0)||
      p->smart_head_gain_word!=ws_gain_word(ws_controller_gain))return failure(ERROR_INVALID_DATA);''')


def check_gain(run, runtime, output):
    for gain, word in ((1, 8), (3, 136)):
        session, request = str(uuid.uuid4()), str(uuid.uuid4())
        path = output / f'test-controller-gain-{gain}'
        run(f'controller-gain-{gain}', [runtime/'persistent_ingaas.exe', '--offline-recipe-us-session',
            runtime, path, session, 67108864, 100000, gain, 13], input_text=f'C 1 {request}\nQ\n')
        expected = {'gain_protocol': 1, 'controller_gain': gain, 'controller_gain_readback': gain,
                    'analog_gain_readback': gain, 'smart_head_gain_word': word, 'controller_gain_verified': True}
        for name in ('ready.json', 'frame-000001/frame.json'):
            receipt = json.loads((path / name).read_text())
            assert all(type(receipt.get(key)) is type(value) and receipt[key] == value
                       for key, value in expected.items()), (name, receipt)
        closed = json.loads((path / 'closed.json').read_text())
        assert closed['cleanup_verified'] and not closed['error'] and closed['completed_frames'] == 1
    path = output / 'test-rejected-controller-gain'
    run('reject-unlisted-controller-gain', [runtime/'persistent_ingaas.exe', '--offline-recipe-us-session',
        runtime, path, str(uuid.uuid4()), 67108864, 100000, 2, 13], input_text='Q\n', expected_exit=64)
    assert not path.exists()
