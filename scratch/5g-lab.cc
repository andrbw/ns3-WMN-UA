// 5G NR lab for ns-3.48 with 5G-LENA v5.1 (contrib/nr).
#include "ns3/antenna-module.h"
#include "ns3/applications-module.h"
#include "ns3/core-module.h"
#include "ns3/internet-module.h"
#include "ns3/mobility-module.h"
#include "ns3/network-module.h"
#include "ns3/nr-module.h"
#include "ns3/point-to-point-module.h"

#include <algorithm>
#include <array>
#include <cmath>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <limits>
#include <map>
#include <set>
#include <sstream>
#include <vector>

using namespace ns3;

namespace
{
const double CARRIER_HZ = 3.5e9;
const double BANDWIDTH_HZ = 40e6;
const double SOURCE_START = 0.4; // sources start here (s)
const double WARMUP = 0.1;       // the measurement window starts this long after the sources
const double DRAIN = 0.2;        // simulated time after the window (s)
double winStart;
double winStop;

struct Flow
{
    uint32_t ue; // 1, 2, ...
    uint16_t fiveQi;
    uint16_t port;
    uint16_t pdbMs = 0;
    uint64_t tx = 0, rx = 0, windowBytes = 0;
    std::vector<double> delaysMs;
};
std::vector<Flow> flows;

// Downlink transport-block statistics, one entry per RNTI.
struct TbCounters
{
    uint64_t newTbs = 0;
    std::array<uint64_t, 4> sent{}, corrupt{}; // index: attempt - 1
    double mcsSum = 0, sinrDbSum = 0, resources = 0;
};
std::map<uint16_t, TbCounters> tbStats;

void
TbRx(RxPacketTraceParams p)
{
    // Count the attempts received inside the window. Retransmissions that cross the
    // start of the window compensate for those that cross its end.
    const double now = Simulator::Now().GetSeconds();
    if (now < winStart || now >= winStop)
    {
        return;
    }
    auto& c = tbStats[p.m_rnti];
    const uint8_t attempt = std::min<uint8_t>(p.m_rv, 3); // 5G-LENA: rv = attempt - 1
    ++c.sent[attempt];
    c.corrupt[attempt] += p.m_corrupt;
    c.resources += double(p.m_rbAssignedNum) * p.m_numSym;
    if (p.m_rv == 0)
    {
        ++c.newTbs;
        c.mcsSum += p.m_mcs;
        c.sinrDbSum += 10 * std::log10(std::max(p.m_sinr, 1e-12));
    }
}

void
ClientTx(uint32_t f, Ptr<const Packet>)
{
    const double now = Simulator::Now().GetSeconds();
    if (now >= winStart && now < winStop)
    {
        ++flows.at(f).tx;
    }
}

void
SinkRx(uint32_t f, Ptr<const Packet> packet, const Address&)
{
    auto& flow = flows.at(f);
    // Goodput counts every payload byte received inside the measurement window.
    const double now = Simulator::Now().GetSeconds();
    if (now >= winStart && now < winStop)
    {
        flow.windowBytes += packet->GetSize();
    }
    // Delivery ratio and delay follow the packets sent inside the window.
    SeqTsHeader header;
    packet->PeekHeader(header);
    if (header.GetTs().GetSeconds() >= winStart)
    {
        ++flow.rx;
        flow.delaysMs.push_back((Simulator::Now() - header.GetTs()).GetSeconds() * 1000);
    }
}

// Nearest-rank percentile of sorted values.
double
Percentile(const std::vector<double>& sorted, double q)
{
    if (sorted.empty())
    {
        return std::numeric_limits<double>::quiet_NaN();
    }
    const size_t rank = static_cast<size_t>(std::ceil(q * sorted.size()));
    return sorted.at(std::max<size_t>(rank, 1) - 1);
}

std::string
PatternString(const std::string& name)
{
    if (name == "dynamic")
    {
        return "F|F|F|F|F|F|F|F|F|F|";
    }
    if (name == "dl-heavy")
    {
        return "DL|DL|DL|S|UL|DL|DL|DL|S|UL|";
    }
    if (name == "ul-heavy")
    {
        return "DL|S|UL|UL|UL|DL|S|UL|UL|UL|";
    }
    NS_ABORT_MSG("pattern must be dynamic, dl-heavy or ul-heavy");
}

std::vector<double>
ParseList(const std::string& text)
{
    std::vector<double> values;
    std::stringstream stream(text);
    for (std::string item; std::getline(stream, item, ',');)
    {
        values.push_back(std::stod(item));
    }
    return values;
}

// Value for a CSV cell; undefined values become empty cells.
std::string
Cell(double v)
{
    std::ostringstream out;
    if (std::isfinite(v))
    {
        out << std::setprecision(10) << v;
    }
    return out.str();
}
} // namespace

int
main(int argc, char* argv[])
{
    std::string distance = "150", lowLatencyUes, direction = "dl";
    std::string pattern = "dynamic", scheduler = "pf", combining = "ir", prefix = "results/baseline";
    uint32_t numerology = 1, payload = 1000, mcs = 16;
    double txPower = 30, rateMbps = 1, duration = 1;
    bool amc = true, harq = true;

    CommandLine cmd(__FILE__);
    cmd.AddValue("distance", "Comma-separated gNB-UE distances in metres, one per UE", distance);
    cmd.AddValue("direction", "Direction of the flows: dl or ul", direction);
    cmd.AddValue("rateMbps", "Offered payload rate per flow in Mbit/s", rateMbps);
    cmd.AddValue("payload", "UDP payload in bytes, from 12 to 1400", payload);
    cmd.AddValue("lowLatencyUes", "Comma-separated UEs whose flow has 5QI 83 instead of 9", lowLatencyUes);
    cmd.AddValue("numerology", "Numerology mu of the carrier (0..2)", numerology);
    cmd.AddValue("pattern", "TDD pattern: dynamic, dl-heavy or ul-heavy", pattern);
    cmd.AddValue("txPower", "gNB transmit power in dBm", txPower);
    cmd.AddValue("scheduler", "MAC scheduler (OFDMA): rr, pf, mr or qos", scheduler);
    cmd.AddValue("amc", "Adapt the MCS to the channel (1) or use a fixed MCS (0)", amc);
    cmd.AddValue("mcs", "MCS index of Table 1 (0..28) used with amc=0", mcs);
    cmd.AddValue("harq", "Enable HARQ retransmissions (up to 3)", harq);
    cmd.AddValue("combining", "HARQ soft combining: ir (incremental redundancy) or cc (Chase)", combining);
    cmd.AddValue("duration", "Measurement window in seconds", duration);
    cmd.AddValue("prefix", "Output prefix; parent directories are created", prefix);
    cmd.Parse(argc, argv);

    const std::vector<double> ueDistance = ParseList(distance);
    const uint32_t nUes = ueDistance.size();
    std::set<uint32_t> lowLatency;
    for (double ue : ParseList(lowLatencyUes))
    {
        lowLatency.insert(static_cast<uint32_t>(ue));
    }
    const bool dl = direction == "dl";
    NS_ABORT_MSG_IF(!dl && direction != "ul", "direction must be dl or ul");
    NS_ABORT_MSG_IF(numerology > 2, "numerology must be 0, 1 or 2 (FR1)");
    NS_ABORT_MSG_IF(scheduler != "rr" && scheduler != "pf" && scheduler != "mr" && scheduler != "qos",
                    "scheduler must be rr, pf, mr or qos");
    NS_ABORT_MSG_IF(mcs > 28, "mcs must be 0..28");
    NS_ABORT_MSG_IF(combining != "ir" && combining != "cc", "combining must be ir or cc");
    NS_ABORT_MSG_IF(nUes < 1 || nUes > 64 || *std::min_element(ueDistance.begin(), ueDistance.end()) < 1,
                    "distance needs 1 to 64 values of at least 1 m");
    NS_ABORT_MSG_IF(!lowLatency.empty() && (*lowLatency.begin() < 1 || *lowLatency.rbegin() > nUes),
                    "lowLatencyUes must be between 1 and the number of UEs");
    NS_ABORT_MSG_IF(rateMbps <= 0 || duration <= 0 || payload < 12 || payload > 1400,
                    "Invalid rate, duration or payload");

    const std::filesystem::path parent = std::filesystem::path(prefix).parent_path();
    if (!parent.empty())
    {
        std::filesystem::create_directories(parent);
    }
    winStart = SOURCE_START + WARMUP;
    winStop = winStart + duration;
    const double simulationStop = winStop + DRAIN;

    // RLC unacknowledged mode
    Config::SetDefault("ns3::NrRlcUm::MaxTxBufferSize", UintegerValue(10000000));
    Config::SetDefault("ns3::NrRlcUm::BufferStatusReportTimer", TimeValue(MilliSeconds(1)));
    Config::SetDefault("ns3::NrRlcUm::ReorderingTimer", TimeValue(MilliSeconds(10)));
    // No discarding of new packets when the oldest one exceeds the PDB: queues simply grow.
    Config::SetDefault("ns3::NrRlcUm::EnablePdcpDiscarding", BooleanValue(false));
    Config::SetDefault("ns3::NrGnbRrc::QosFlowToRlcMapping", EnumValue(NrGnbRrc::RLC_UM_ALWAYS));

    // Error model: HARQ combining method (Ir/Cc) and MCS table (T1).
    const std::string errorModel =
        std::string("ns3::NrEesm") + (combining == "ir" ? "Ir" : "Cc") + "T1";
    Config::SetDefault("ns3::NrAmc::ErrorModelType", TypeIdValue(TypeId::LookupByName(errorModel)));

    // Nodes: the gNB at the origin, all UEs in the same direction and static.
    NodeContainer gnbNodes, ueNodes;
    gnbNodes.Create(1);
    ueNodes.Create(nUes);
    MobilityHelper mobility;
    mobility.SetMobilityModel("ns3::ConstantPositionMobilityModel");
    mobility.Install(gnbNodes);
    mobility.Install(ueNodes);
    gnbNodes.Get(0)->GetObject<MobilityModel>()->SetPosition(Vector(0, 0, 10));
    for (uint32_t i = 0; i < nUes; ++i)
    {
        ueNodes.Get(i)->GetObject<MobilityModel>()->SetPosition(Vector(ueDistance[i], 0, 1.5));
    }

    Ptr<NrPointToPointEpcHelper> epcHelper = CreateObject<NrPointToPointEpcHelper>();
    epcHelper->SetAttribute("S1uLinkDelay", TimeValue(MilliSeconds(0)));
    Ptr<IdealBeamformingHelper> beamformingHelper = CreateObject<IdealBeamformingHelper>();
    beamformingHelper->SetAttribute("BeamformingMethod",
                                    TypeIdValue(DirectPathBeamforming::GetTypeId()));
    Ptr<NrHelper> nrHelper = CreateObject<NrHelper>();
    // 5G-LENA needs a beamforming method. With one antenna element it has no effect.
    nrHelper->SetBeamformingHelper(beamformingHelper);
    nrHelper->SetEpcHelper(epcHelper);

    // Spectrum: one carrier with one bandwidth part.
    CcBwpCreator ccBwpCreator;
    CcBwpCreator::SimpleOperationBandConf bandConf(CARRIER_HZ, BANDWIDTH_HZ, 1);
    OperationBandInfo band = ccBwpCreator.CreateOperationBandContiguousCc(bandConf);
    Ptr<NrChannelHelper> channelHelper = CreateObject<NrChannelHelper>();
    channelHelper->ConfigureFactories("UMi", "LOS", "ThreeGpp");
    channelHelper->SetPathlossAttribute("ShadowingEnabled", BooleanValue(false));
    channelHelper->AssignChannelsToBands({band});
    BandwidthPartInfoPtrVector allBwps = CcBwpCreator::GetAllBwps({band});

    // One isotropic antenna element at the gNB and at each UE.
    const auto element = PointerValue(CreateObject<IsotropicAntennaModel>());
    nrHelper->SetUeAntennaAttribute("NumRows", UintegerValue(1));
    nrHelper->SetUeAntennaAttribute("NumColumns", UintegerValue(1));
    nrHelper->SetUeAntennaAttribute("AntennaElement", element);
    nrHelper->SetGnbAntennaAttribute("NumRows", UintegerValue(1));
    nrHelper->SetGnbAntennaAttribute("NumColumns", UintegerValue(1));
    nrHelper->SetGnbAntennaAttribute("AntennaElement", element);

    // Resource block groups
    const uint32_t rbs = static_cast<uint32_t>(0.96 * BANDWIDTH_HZ / (12 * 15e3 * (1 << numerology)));
    const uint32_t rbgSize = rbs <= 36 ? 2 : rbs <= 72 ? 4 : rbs <= 144 ? 8 : 16;
    nrHelper->SetAttribute("NumRbPerRbg", UintegerValue(rbgSize));

    // Frame structure and transmit power.
    nrHelper->SetGnbPhyAttribute("Pattern", StringValue(PatternString(pattern)));
    nrHelper->SetGnbPhyAttribute("Numerology", UintegerValue(numerology));
    nrHelper->SetGnbPhyAttribute("TxPower", DoubleValue(txPower));
    nrHelper->SetUePhyAttribute("TxPower", DoubleValue(23));
    // Keep the gNB power spectral density constant, so that the SINR of a UE
    // does not depend on how many RBs the scheduler uses in a slot.
    nrHelper->SetGnbPhyAttribute("PowerAllocationType",
                                 EnumValue(NrSpectrumValueHelper::UNIFORM_POWER_ALLOCATION_BW));

    // Scheduler.
    const std::map<std::string, std::string> schedulers = {{"rr", "RR"},
                                                           {"pf", "PF"},
                                                           {"mr", "MR"},
                                                           {"qos", "Qos"}};
    nrHelper->SetSchedulerTypeId(
        TypeId::LookupByName("ns3::NrMacSchedulerOfdma" + schedulers.at(scheduler)));
    if (scheduler == "qos")
    {
        nrHelper->SetSchedulerAttribute("SchedLcAlgorithmType",
                                        TypeIdValue(NrMacSchedulerLcQos::GetTypeId()));
    }

    // HARQ and link adaptation.
    nrHelper->SetSchedulerAttribute("EnableHarqReTx", BooleanValue(harq));
    nrHelper->SetDlErrorModel(errorModel);
    nrHelper->SetUlErrorModel(errorModel);
    nrHelper->SetGnbDlAmcAttribute("AmcModel", EnumValue(NrAmc::ErrorModel));
    nrHelper->SetGnbUlAmcAttribute("AmcModel", EnumValue(NrAmc::ErrorModel));
    nrHelper->SetSchedulerAttribute("FixedMcsDl", BooleanValue(!amc));
    nrHelper->SetSchedulerAttribute("FixedMcsUl", BooleanValue(!amc));
    if (!amc)
    {
        nrHelper->SetSchedulerAttribute("StartingMcsDl", UintegerValue(mcs));
        nrHelper->SetSchedulerAttribute("StartingMcsUl", UintegerValue(mcs));
    }

    NetDeviceContainer gnbDevs = nrHelper->InstallGnbDevice(gnbNodes, allBwps);
    NetDeviceContainer ueDevs = nrHelper->InstallUeDevice(ueNodes, allBwps);
    nrHelper->AssignStreams({.gnbDevs = gnbDevs, .ueDevs = ueDevs});

    // Core network and IP.
    auto [remoteHost, remoteHostAddress] = epcHelper->SetupRemoteHost("100Gb/s", 2500, Seconds(0));
    InternetStackHelper internet;
    internet.Install(ueNodes);
    Ipv4InterfaceContainer ueIfaces = epcHelper->AssignUeIpv4Address(ueDevs);
    nrHelper->AttachToClosestGnb(ueDevs, gnbDevs);

    // One flow per UE. Low-latency flows use the delay-critical GBR 5QI 83 (PDB 10 ms);
    // the other flows use the default non-GBR 5QI 9.
    const double interval = 8.0 * payload / (rateMbps * 1e6);
    auto phase = CreateObject<UniformRandomVariable>();
    phase->SetStream(10000);
    flows.reserve(nUes);
    for (uint32_t f = 0; f < nUes; ++f)
    {
        const bool lowLat = lowLatency.contains(f + 1);
        flows.push_back({f + 1,
                         static_cast<uint16_t>(lowLat ? 83 : 9),
                         static_cast<uint16_t>(1001 + f)});
        auto& flow = flows.back();
        Ptr<Node> sender = dl ? remoteHost : ueNodes.Get(f);
        Ptr<Node> receiver = dl ? ueNodes.Get(f) : remoteHost;
        const Ipv4Address destination = dl ? ueIfaces.GetAddress(f) : remoteHostAddress;

        PacketSinkHelper sink("ns3::UdpSocketFactory",
                              InetSocketAddress(Ipv4Address::GetAny(), flow.port));
        auto sinkApps = sink.Install(receiver);
        sinkApps.Start(Seconds(0));
        sinkApps.Stop(Seconds(simulationStop));
        sinkApps.Get(0)->TraceConnectWithoutContext("Rx", MakeBoundCallback(&SinkRx, f));

        UdpClientHelper client(destination, flow.port);
        client.SetAttribute("MaxPackets", UintegerValue(std::numeric_limits<uint32_t>::max()));
        client.SetAttribute("PacketSize", UintegerValue(payload));
        client.SetAttribute("Interval", TimeValue(Seconds(interval)));
        auto source = client.Install(sender);
        source.Get(0)->TraceConnectWithoutContext("Tx", MakeBoundCallback(&ClientTx, f));
        // A random start time, drawn once per run.
        source.Start(Seconds(SOURCE_START + phase->GetValue(0, interval)));
        source.Stop(Seconds(winStop));

        // Dedicated QoS flow with the requested 5QI. A GBR flow is guaranteed its offered rate.
        NrGbrQosInformation gbr;
        if (lowLat)
        {
            gbr.gbrDl = gbr.gbrUl = gbr.mbrDl = gbr.mbrUl = rateMbps * 1e6;
        }
        NrQosFlow qos(static_cast<NrQosFlow::FiveQi>(flow.fiveQi), gbr);
        flow.pdbMs = qos.GetPacketDelayBudgetMs();
        NrQosRule::PacketFilter filter;
        if (dl)
        {
            filter.direction = NrQosRule::DOWNLINK;
            filter.localPortStart = flow.port;
            filter.localPortEnd = flow.port;
        }
        else
        {
            filter.direction = NrQosRule::UPLINK;
            filter.remotePortStart = flow.port;
            filter.remotePortEnd = flow.port;
        }
        Ptr<NrQosRule> rule = Create<NrQosRule>();
        rule->Add(filter);
        nrHelper->ActivateDedicatedQosFlow(ueDevs.Get(f), qos, rule);
    }

    // Transport-block trace of the downlink, at the UEs.
    auto gnbPhy = NrHelper::GetGnbPhy(gnbDevs.Get(0), 0);
    for (uint32_t i = 0; i < nUes; ++i)
    {
        NrHelper::GetUePhy(ueDevs.Get(i), 0)
            ->GetSpectrumPhy()
            ->TraceConnectWithoutContext("RxPacketTraceUe", MakeCallback(&TbRx));
    }

    Simulator::Stop(Seconds(simulationStop));
    Simulator::Run();

    std::ofstream flowsOut(prefix + "-flows.csv");
    flowsOut << "ue,direction,five_qi,pdb_ms,distance_m,tx_packets,rx_packets,pdr,goodput_mbps,"
             << "mean_delay_ms,p5_delay_ms,p50_delay_ms,p95_delay_ms,within_pdb\n";
    // Delay distribution, rounded to 1 us, so that runs can be pooled.
    std::ofstream delaysOut(prefix + "-delays.csv");
    delaysOut << "ue,delay_ms,packets\n";
    for (auto& flow : flows)
    {
        auto& delays = flow.delaysMs;
        std::sort(delays.begin(), delays.end());
        const double nan = std::numeric_limits<double>::quiet_NaN();
        double sum = 0;
        uint64_t within = 0;
        std::map<int64_t, uint64_t> histogram;
        for (double d : delays)
        {
            sum += d;
            within += (d <= flow.pdbMs);
            ++histogram[std::llround(d * 1000)];
        }
        // within_pdb: fraction of the sent packets that arrive within the packet delay budget.
        flowsOut << flow.ue << ',' << direction << ',' << flow.fiveQi << ',' << flow.pdbMs << ','
                 << ueDistance[flow.ue - 1] << ',' << flow.tx << ',' << flow.rx << ','
                 << Cell(flow.tx ? double(flow.rx) / flow.tx : nan) << ','
                 << Cell(flow.windowBytes * 8.0 / duration / 1e6) << ','
                 << Cell(delays.empty() ? nan : sum / delays.size()) << ','
                 << Cell(Percentile(delays, 0.05)) << ',' << Cell(Percentile(delays, 0.50)) << ','
                 << Cell(Percentile(delays, 0.95)) << ','
                 << Cell(flow.tx ? double(within) / flow.tx : nan) << '\n';
        for (const auto& [us, packets] : histogram)
        {
            delaysOut << flow.ue << ',' << us / 1000.0 << ',' << packets << '\n';
        }
    }

    std::ofstream tbOut(prefix + "-tb.csv");
    tbOut << "ue,new_tbs";
    for (const char* name : {"sent", "corrupt"})
    {
        for (uint32_t k = 1; k <= 4; ++k)
        {
            tbOut << ',' << name << '_' << k;
        }
    }
    tbOut << ",mean_mcs,mean_sinr_db,rb_symbols\n";
    for (uint32_t i = 0; i < nUes; ++i)
    {
        const uint16_t rnti = DynamicCast<NrUeNetDevice>(ueDevs.Get(i))->GetRrc()->GetRnti();
        const TbCounters c = tbStats[rnti];
        const double n = c.newTbs;
        tbOut << i + 1 << ',' << c.newTbs;
        for (auto v : c.sent)
        {
            tbOut << ',' << v;
        }
        for (auto v : c.corrupt)
        {
            tbOut << ',' << v;
        }
        tbOut << ',' << Cell(c.mcsSum / n) << ',' << Cell(c.sinrDbSum / n) << ','
              << Cell(c.resources) << '\n';
    }

    std::ofstream meta(prefix + "-config.csv");
    auto text = [](std::string s) {
        std::replace(s.begin(), s.end(), ',', ';');
        return s;
    };
    meta << "distance_m,direction,rate_mbps,payload_bytes,low_latency_ues,numerology,"
         << "pattern,rbs,rbg_size,slot_ms,tx_power_dbm,scheduler,amc,mcs,harq,combining,duration_s,seed,run\n"
         << text(distance) << ',' << direction << ',' << rateMbps << ','
         << payload << ',' << text(lowLatencyUes) << ',' << numerology << ',' << pattern << ','
         << gnbPhy->GetRbNum() << ',' << rbgSize << ',' << gnbPhy->GetSlotPeriod().GetSeconds() * 1000 << ','
         << txPower << ',' << scheduler << ',' << amc << ',' << mcs << ',' << harq << ','
         << combining << ',' << duration << ',' << RngSeedManager::GetSeed() << ','
         << RngSeedManager::GetRun() << '\n';
    Simulator::Destroy();
    return 0;
}
