#define _GNU_SOURCE
/* Niawell PIC experimental Software UART, Pi 3A+/Zero2W BCM gpio.
 * Physical Pin 29 = GPIO5 TX (3.3V), physical Pin 31 = GPIO6 RX.
 * 9600 8N1. TX native C monotonic timing (same design as SIM800 helper),
 * RX Linux gpiochip kernel edge timestamps (never Python bit sampling).
 * Ordinary Linux is not hard real time: field qualification required.
 * No automatic pin direction swapping or arbitrary GPIO scanning.
 */
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <linux/gpio.h>
#include <poll.h>
#include <sched.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>

#define TX 5u
#define RX 6u
#define BAUD 9600u
#define BIT_NS ((1000000000ULL+BAUD/2)/BAUD)
#define LINK "/run/niawell-pic-softuart"
#define LOCK "/run/niawell-pic-softuart.lock"
#define APPROVED "/etc/niawell/pic_gpio_electrically_verified"
#define BENCH_APPROVED "/run/niawell-pic-bench-approval"
#define BENCH_MAX_IDLE_S 75
#define MAX_TX 128
#define MAX_EDGES 4096
#define GPFSEL0 0x00
#define GPSET0  0x1c
#define GPCLR0  0x28
#define GPLEV0  0x34
static volatile sig_atomic_t running=1;
static volatile uint32_t *gpio=NULL;
static void caught(int sig) {(void)sig;running=0;}
static uint64_t now_ns(void){struct timespec t;clock_gettime(CLOCK_MONOTONIC,&t);return (uint64_t)t.tv_sec*1000000000ULL+t.tv_nsec;}
static void until_ns(uint64_t deadline){while(running && now_ns()<deadline){
#if defined(__aarch64__) || defined(__arm__)
__asm__ __volatile__("yield" ::: "memory");
#endif
}}
static void pin_mode(unsigned n,int output){unsigned i=n/10u,k=n%10u*3u;uint32_t v=gpio[i];v&=~(7u<<k);if(output)v|=1u<<k;gpio[i]=v;__sync_synchronize();}
static void pin_write(unsigned n,int v){gpio[(v?GPSET0:GPCLR0)/4u]=(1u<<n);__sync_synchronize();}
static int pin_read(unsigned n){return !!(gpio[GPLEV0/4u]&(1u<<n));}
static int init_gpiomem(int *fd){
 *fd=open("/dev/gpiomem",O_RDWR|O_SYNC|O_CLOEXEC);
 if(*fd<0)*fd=open("/dev/gpiomem0",O_RDWR|O_SYNC|O_CLOEXEC);
 if(*fd<0)return -1;
 void *m=mmap(NULL,4096,PROT_READ|PROT_WRITE,MAP_SHARED,*fd,0);
 if(m==MAP_FAILED)return -1;
 gpio=m;return 0;
}
/* Edge times recorded in the kernel, not subject to wake/scheduling jitter. */
typedef struct {uint64_t time; uint8_t level;} Edge;
typedef struct {Edge e[MAX_EDGES];int n;int initial_level;} Decode;
static void consume(Decode*d,int n,int last){
 if(n<=0)return;
 if(n>d->n)n=d->n;
 memmove(d->e,d->e+n,(size_t)(d->n-n)*sizeof(d->e[0]));
 d->n-=n; d->initial_level=last;
}
static int decode_one(Decode *d,uint64_t now,uint8_t *out){
 /* Seek high->low start edge. Any edge between start and stop is a data edge,
  * not a frame start. Frame boundaries are >=9.5 bit times apart. */
 int prev=d->initial_level, start=-1;
 for(int k=0;k<d->n;k++){
  if(prev==1 && d->e[k].level==0){start=k;break;}
  prev=d->e[k].level;
 }
 if(start<0){if(d->n)consume(d,d->n,d->e[d->n-1].level);return 0;}
 if(start>0){consume(d,start,1);start=0;}
 uint64_t t0=d->e[0].time;
 if(now<t0+11u*BIT_NS)return 0;
 int index=0,level=0;uint8_t value=0;
 for(int b=0;b<8;b++){
  uint64_t sample=t0+BIT_NS*(uint64_t)(b+1)+BIT_NS/2;
  while(index+1<d->n && d->e[index+1].time<=sample){index++;level=d->e[index].level;}
  if(level)value|=(uint8_t)(1u<<b);
 }
 uint64_t stop=t0+BIT_NS*9u+BIT_NS/2;
 while(index+1<d->n && d->e[index+1].time<=stop){index++;level=d->e[index].level;}
 int valid=level==1;
 /* Leave any falling edge after stop sample (next start bit) intact. */
 int remove=0,last=d->initial_level;
 while(remove<d->n && d->e[remove].time<=stop){last=d->e[remove].level;remove++;}
 consume(d,remove,last);
 if(valid){*out=value;return 1;}
 return -1;
}
static int init_rx(int*chipfd,int*eventfd){
 *chipfd=open("/dev/gpiochip0",O_RDONLY|O_CLOEXEC);
 if(*chipfd<0)return -1;
 struct gpioevent_request req={0};
 req.lineoffset=RX;
 req.handleflags=GPIOHANDLE_REQUEST_INPUT;
#ifdef GPIOHANDLE_REQUEST_BIAS_PULL_UP
 req.handleflags|=GPIOHANDLE_REQUEST_BIAS_PULL_UP;
#endif
 req.eventflags=GPIOEVENT_REQUEST_RISING_EDGE|GPIOEVENT_REQUEST_FALLING_EDGE;
 strncpy(req.consumer_label,"niawell-pic-rx",sizeof(req.consumer_label)-1);
 if(ioctl(*chipfd,GPIO_GET_LINEEVENT_IOCTL,&req)<0)return -1;
 *eventfd=req.fd;
 fcntl(*eventfd,F_SETFL,fcntl(*eventfd,F_GETFL)|O_NONBLOCK);
 return 0;
}
static int tx_frame(const uint8_t*data,size_t len){
 if(len>MAX_TX)return -1;
 /* Stop bits and Modbus silence are respected by the protocol service. */
 pin_mode(TX,1);pin_write(TX,1);
 /* Short bounded native TX burst; request RT priority only during this burst.
  * Failure to obtain it is nonfatal and will be visible as CRC timeouts.
  */
 int oldpolicy=sched_getscheduler(0);
 struct sched_param oldparam={0}, rt={.sched_priority=25};
 int have_old=(oldpolicy>=0 && sched_getparam(0,&oldparam)==0);
 int realtime=have_old && sched_setscheduler(0,SCHED_FIFO,&rt)==0;
 uint64_t t=now_ns()+BIT_NS*2;
 for(size_t i=0;i<len;i++){
  uint8_t c=data[i];
  until_ns(t);pin_write(TX,0);t+=BIT_NS;
  for(int bit=0;bit<8;bit++){until_ns(t);pin_write(TX,(c>>bit)&1);t+=BIT_NS;}
  until_ns(t);pin_write(TX,1);t+=BIT_NS;
 }
 until_ns(t);pin_write(TX,1);
 if(realtime) (void)sched_setscheduler(0,oldpolicy,&oldparam);
 return running?0:-1;
}
static int make_pty(int *master,int *slave){
 *master=posix_openpt(O_RDWR|O_NOCTTY|O_NONBLOCK|O_CLOEXEC);
 if(*master<0||grantpt(*master)||unlockpt(*master))return -1;
 char *dev=ptsname(*master);if(!dev)return -1;
 *slave=open(dev,O_RDWR|O_NOCTTY|O_CLOEXEC);if(*slave<0)return -1;
 struct termios t;if(tcgetattr(*slave,&t))return -1;
 cfmakeraw(&t);cfsetispeed(&t,B9600);cfsetospeed(&t,B9600);
 if(tcsetattr(*slave,TCSANOW,&t))return -1;
 struct group*g=getgrnam("dialout");if(g)(void)chown(dev,0,g->gr_gid);
 (void)chmod(dev,0660);
 if(symlink(dev,LINK))return -1;
 return 0;
}
int main(int argc,char **argv){
 if(argc==2&&!strcmp(argv[1],"--describe")){
  puts("NIAWELL_GPIO_SOFTUART_C_V94 TX_GPIO5_PIN29 RX_GPIO6_PIN31 BAUD9600 EDGE_RX");return 0;
 }
 if(argc!=2||strcmp(argv[1],"--bridge")){fputs("Usage: --describe | --bridge\n",stderr);return 2;}
 int permanent_approval = (access(APPROVED,R_OK)==0);
 int bench_approval = 0;
 struct stat bench_stat;
 if (!permanent_approval && stat(BENCH_APPROVED,&bench_stat)==0 &&
     bench_stat.st_uid==0 && S_ISREG(bench_stat.st_mode) &&
     bench_stat.st_mtime <= time(NULL) && time(NULL)-bench_stat.st_mtime <= BENCH_MAX_IDLE_S)
     bench_approval=1;
 if(geteuid()!=0||(!permanent_approval&&!bench_approval)){
     fputs("ERROR: GPIO electrical approval required. No pins driven.\n",stderr);return 3;
 }
 int lockfd=open(LOCK,O_CREAT|O_RDWR|O_CLOEXEC,0600);
 if(lockfd<0||flock(lockfd,LOCK_EX|LOCK_NB)){perror("bridge lock");return 4;}
 struct stat st;if(lstat(LINK,&st)==0){if(!S_ISLNK(st.st_mode)){fputs("ERROR: non-symlink bridge path\n",stderr);return 5;}unlink(LINK);}
 signal(SIGINT,caught);signal(SIGTERM,caught);
 int gpiofd=-1,chipfd=-1,eventfd=-1,master=-1,slave=-1,ret=6;
 if(init_gpiomem(&gpiofd)){perror("gpiomem");goto done;}
 if(init_rx(&chipfd,&eventfd)){perror("GPIO RX edge request");goto done;}
 /* If idle isn't high, DO NOT start driving anything: PIC TX should idle high. */
 if(pin_read(RX)!=1){fputs("ERROR: PIC RX line not idle-high; no GPIO TX enabled\n",stderr);goto done;}
 pin_write(TX,1);pin_mode(TX,1);
 if(make_pty(&master,&slave)){perror("PTY");goto done;}
 puts("NIAWELL_PIC_BRIDGE_READY=/run/niawell-pic-softuart TX=GPIO5 RX=GPIO6");fflush(stdout);
 Decode dec={.n=0,.initial_level=1};uint8_t rx_bytes[512];
 ret=0;
 while(running){
  if (bench_approval) {
   struct stat current;
   if (stat(BENCH_APPROVED,&current)!=0 || current.st_uid!=0 ||
       !S_ISREG(current.st_mode) || time(NULL)-current.st_mtime>BENCH_MAX_IDLE_S) {
    fputs("BENCH APPROVAL EXPIRED: stopping GPIO bridge safely\n",stderr);
    ret=0;break;
   }
  }
  struct pollfd fds[2]={{.fd=master,.events=POLLIN},{.fd=eventfd,.events=POLLIN}};
  int ready=poll(fds,2,2);
  if(ready<0 && errno!=EINTR){ret=7;break;}
  if(ready>0 && (fds[0].revents&POLLIN)){
   uint8_t buffer[MAX_TX];ssize_t n=read(master,buffer,sizeof(buffer));
   if(n>0&&tx_frame(buffer,(size_t)n)){fputs("TX timing error\n",stderr);ret=8;break;}
  }
  if(ready>0 && (fds[1].revents&POLLIN)){
   struct gpioevent_data ev;
   while(read(eventfd,&ev,sizeof(ev))==(ssize_t)sizeof(ev)){
    if(dec.n>=MAX_EDGES){fputs("RX edge overrun; discard unsafe frame\n",stderr);dec.n=0;dec.initial_level=1;}
    dec.e[dec.n++]=(Edge){.time=ev.timestamp,.level=(uint8_t)(ev.id==GPIOEVENT_EVENT_RISING_EDGE)};
   }
  }
  int count=0;uint8_t value=0;int decoded;
  while(count<(int)sizeof(rx_bytes) && (decoded=decode_one(&dec,now_ns(),&value))!=0){
   if(decoded==1)rx_bytes[count++]=value;
  }
  int off=0;while(off<count&&running){ssize_t n=write(master,rx_bytes+off,(size_t)(count-off));
   if(n>0){off+=(int)n;continue;}
   if(n<0&&(errno==EAGAIN||errno==EINTR)){usleep(1000);continue;}
   ret=9;running=0;break;
  }
 }
 done:
 unlink(LINK);
 if(master>=0)close(master);
 if(slave>=0)close(slave);
 if(gpio){pin_write(TX,1);pin_mode(TX,0);pin_mode(RX,0);munmap((void*)gpio,4096);}
 if(gpiofd>=0)close(gpiofd);
 if(eventfd>=0)close(eventfd);
 if(chipfd>=0)close(chipfd);
 close(lockfd);return ret;
}
