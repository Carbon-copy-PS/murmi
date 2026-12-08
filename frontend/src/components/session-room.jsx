import { lazy, Suspense, useState, useEffect, useRef } from 'react'
import useMediaQuery from '../utils/use-media-query'
import { useTranslation } from 'react-i18next'
import { APP_NAME } from '../constants/app'
import { getLanguage } from '../constants/languages'
import { resolveUiLanguage } from '../i18n'
import TranscriptPanel from './TranscriptPanel'
import { usesTraditionalChinese } from '../utils/transcript-text'
import StatementsPanel from './StatementsPanel'
import ResultsPanel from './ResultsPanel'
import ParticipantsPanel from './ParticipantsPanel'
import SettingsPanel from './settings-panel'
import ShareModal from './ShareModal'
import ConfirmDialog from './ConfirmDialog'
import ThemeToggle from './ThemeToggle'
import { requestPermission, notify } from '../notifications'
import { saveName, saveSession, hasOnboarded, setOnboarded } from '../identity'
import {
  startRoomTour,
  TOUR_TRANSCRIPT,
  TOUR_STATEMENTS,
  TOUR_RESULTS,
  TOUR_COMMON_GROUND_HISTORY,
  TOUR_PARTICIPANTS,
} from '../utils/room-tour'
import { createRoomSocket } from '../utils/room-socket'
import CommonGroundPopup from './common-ground-popup'
import { DEFAULT_CG_MODE, DEFAULT_CG_INSTRUCTIONS } from '../constants/common-ground-mode'
import { getReportCopy } from './final-report/report-copy'
import UsageMeter from './billing/UsageMeter'
import HostBillingBanner from './billing/HostBillingBanner'
import UpgradeDialog from './billing/UpgradeDialog'
import PreStartWarning from './billing/PreStartWarning'
import {
  ACCOUNT_EVENT,
  LOW_TIME_MINUTES,
  WARN_FRACTION,
  readFlag,
  sessionMinutesLeft,
  usedFraction,
  warn80Key,
  writeFlag,
} from './billing/billing-ui'

const noop = () => {}
const TraditionalTranscriptPanel = lazy(() => import('./TraditionalTranscriptPanel'))

const REALTIME_SAMPLE_RATE = 24000
const AUDIO_BUFFER_SIZE = 4096
const AUTO_APPROVE_MS = 5000
// plan_limit codes that stop AI for the session (billing owner only).
const PLAN_BLOCK_CODES = [
  'ai_paused', 'allowance_exhausted', 'email_unverified', 'no_owner', 'daily_cap', 'global_spend_limit', 'past_due',
]
// Blocks that more discussion time fixes: the owner gets the upgrade dialog.
const UPGRADE_CODES = ['ai_paused', 'allowance_exhausted', 'past_due']
// Abuse backstops, not allowance problems: a neutral notice, never the upgrade dialog.
const SAFETY_CODES = ['daily_cap', 'global_spend_limit']

function resampleBuffer(buffer, inputRate, outputRate) {
  if (inputRate === outputRate) return buffer

  const outputLength = Math.round(buffer.length * outputRate / inputRate)
  const output = new Float32Array(outputLength)

  for (let i = 0; i < outputLength; i++) {
    const sourceIndex = i * inputRate / outputRate
    const before = Math.floor(sourceIndex)
    const after = Math.min(before + 1, buffer.length - 1)
    const weight = sourceIndex - before
    output[i] = buffer[before] * (1 - weight) + buffer[after] * weight
  }

  return output
}

function encodePcm16(samples) {
  const buffer = new ArrayBuffer(samples.length * 2)
  const view = new DataView(buffer)

  for (let i = 0; i < samples.length; i++) {
    const sample = Math.max(-1, Math.min(1, samples[i]))
    view.setInt16(i * 2, sample < 0 ? sample * 0x8000 : sample * 0x7fff, true)
  }

  return buffer
}

function arrayBufferToBase64(buffer) {
  const bytes = new Uint8Array(buffer)
  let binary = ''
  for (let i = 0; i < bytes.length; i += 0x8000) {
    const chunk = bytes.subarray(i, i + 0x8000)
    binary += String.fromCharCode(...chunk)
  }
  return btoa(binary)
}

function EditIcon() {
  return (
    <svg className="field-edit-icon" viewBox="0 0 24 24" width="14" height="14" aria-hidden="true">
      <path
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        d="M12 20h9M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z"
      />
    </svg>
  )
}

const NO_EXPORTS = { pdf: false, data: false, summary: false, ownerNote: false }

const SPLIT_LAYOUT_QUERY = '(min-width: 1024px)'

export default function SessionRoom({ sessionId, userName, userLanguage, wantsHost, onLeave }) {
  const { t, i18n } = useTranslation()
  const [connStatus, setConnStatus] = useState('connecting')
  const connected = connStatus === 'live'
  const [transcript, setTranscript] = useState([])
  const [partialCaption, setPartialCaption] = useState(null)
  const [captionError, setCaptionError] = useState('')
  const [captionFinishing, setCaptionFinishing] = useState(false)
  const [recording, setRecording] = useState(false)
  const [isHost, setIsHost] = useState(false)
  // Billing owner only (plan_status with billingOwner: true); null for everyone else.
  const [hostPlan, setHostPlan] = useState(null)
  // Server-decided exports for this participant (none until the server says so).
  const [exportAccess, setExportAccess] = useState(NO_EXPORTS)
  const [billingState, setBillingState] = useState(null)
  const [graceLeft, setGraceLeft] = useState(0)
  const [upgradeReason, setUpgradeReason] = useState(null)
  const [preStartOpen, setPreStartOpen] = useState(false)
  const [warn80Dismissed, setWarn80Dismissed] = useState(false)
  const [limitNotice, setLimitNotice] = useState(null)
  // Synthesis asked again too soon (any host): a short message with the wait.
  const [rateNotice, setRateNotice] = useState('')
  const rateNoticeTimeoutRef = useRef(null)
  // Co-hosts only: the neutral AI paused state (no reason, no plan, no price).
  const [aiPaused, setAiPaused] = useState(false)
  const [roomError, setRoomError] = useState(null)
  const [isRecorder, setIsRecorder] = useState(false)
  const [view, setView] = useState('record')
  const [statements, setStatements] = useState([])
  const [topic, setTopic] = useState(null)
  const [publicId, setPublicId] = useState(null)
  const [reportStatus, setReportStatus] = useState('none')
  const [reportSnapshot, setReportSnapshot] = useState(null)
  const [reportVersion, setReportVersion] = useState(0)
  const [voteType, setVoteType] = useState('binary')
  const [voteTypeLocked, setVoteTypeLocked] = useState(false)
  const [cgMode, setCgMode] = useState(DEFAULT_CG_MODE)
  const [cgInstructions, setCgInstructions] = useState(DEFAULT_CG_INSTRUCTIONS)
  const [voteCommentsPublic, setVoteCommentsPublic] = useState(true)
  const [expiresAt, setExpiresAt] = useState(null)
  const [votingOpen, setVotingOpen] = useState(true)
  const [votingLifetimeHours, setVotingLifetimeHours] = useState(24)
  const [votingExpiresAt, setVotingExpiresAt] = useState(null)
  const [votingActivity, setVotingActivity] = useState([])
  const [showShare, setShowShare] = useState(false)
  const [confirm, setConfirm] = useState(null)
  const [autoApprove, setAutoApprove] = useState(false)
  const [canAddStatement, setCanAddStatement] = useState(true)
  const [defaultCanAddStatement, setDefaultCanAddStatement] = useState(true)
  const [statementSubmitted, setStatementSubmitted] = useState(false)
  const [heldIds, setHeldIds] = useState(() => new Set())
  const [results, setResults] = useState(null)
  const [commonGroundHistory, setCommonGroundHistory] = useState([])
  const [cgPending, setCgPending] = useState(false)
  const [cgPendingMode, setCgPendingMode] = useState(null)
  const [cgError, setCgError] = useState(null)
  const [cgPopup, setCgPopup] = useState(null)
  const cgSeenIdsRef = useRef(new Set())
  const [recommendationsPending, setRecommendationsPending] = useState(false)
  const [recommendationsError, setRecommendationsError] = useState(null)
  const [recommendationDrafts, setRecommendationDrafts] = useState(null)
  const [participants, setParticipants] = useState([])
  const [presence, setPresence] = useState({ here: 0, votingNow: 0 })
  const [displayName, setDisplayName] = useState(userName)
  const [editingName, setEditingName] = useState(false)
  const [nameDraft, setNameDraft] = useState(userName)
  const [editingTopic, setEditingTopic] = useState(false)
  const [topicDraft, setTopicDraft] = useState('')
  const [roomLanguage, setRoomLanguage] = useState(userLanguage || 'en')
  const Transcript = usesTraditionalChinese(roomLanguage) ? TraditionalTranscriptPanel : TranscriptPanel
  const [tourActive, setTourActive] = useState(false)
  const tourRef = useRef(null)
  const tourStartedRef = useRef(false)

  const approveTimersRef = useRef(new Map())
  const cgTimeoutRef = useRef(null)
  const recommendationsTimeoutRef = useRef(null)

  const tabsWrapRef = useRef(null)
  const tabsScrollRef = useRef(null)

  const wsRef = useRef(null)
  const socketRef = useRef(null)
  const onLeaveRef = useRef(onLeave)
  onLeaveRef.current = onLeave
  const streamRef = useRef(null)
  const audioContextRef = useRef(null)
  const audioCleanupRef = useRef(null)
  const ensureMicPipelineRef = useRef(async () => {})
  const recordingRef = useRef(false)
  const preStartAckRef = useRef(false)
  const participantIdRef = useRef(null)
  const isHostRef = useRef(false)
  const isRecorderRef = useRef(false)
  const publicIdRef = useRef(null)
  const reportStatusRef = useRef('none')

  const unvotedCount = statements.filter((s) => s.approved && !s.hasVoted).length
  const pendingCount = statements.filter((s) => !s.approved).length

  const [nowTick, setNowTick] = useState(() => Date.now())
  const votingExpired = votingExpiresAt != null && nowTick >= votingExpiresAt * 1000
  const votingActive = votingOpen && !votingExpired
  const votingActiveRef = useRef(votingActive)
  votingActiveRef.current = votingActive

  useEffect(() => {
    if (!votingExpiresAt) return undefined
    const id = setInterval(() => setNowTick(Date.now()), 30000)
    return () => clearInterval(id)
  }, [votingExpiresAt])

  useEffect(() => { requestPermission() }, [])

  // 80 % banner: one dismissal per organiser and allowance period.
  const warnKey = hostPlan?.billingOwner ? warn80Key(hostPlan) : null
  useEffect(() => {
    if (warnKey) setWarn80Dismissed(readFlag(warnKey))
  }, [warnKey])

  // Grace countdown runs locally and re-syncs on every billing_state message.
  const graceTicking = billingState?.status === 'grace' && recording
  useEffect(() => {
    if (!graceTicking) return undefined
    const id = setInterval(() => setGraceLeft((left) => Math.max(0, left - 1)), 1000)
    return () => clearInterval(id)
  }, [graceTicking, billingState])

  // Back from checkout in this tab: /api/billing/confirm returns the fresh account.
  useEffect(() => {
    function onAccount(event) {
      const account = event.detail
      if (!account?.authenticated) return
      setHostPlan((prev) => {
        if (!prev?.billingOwner || prev.hostId !== account.hostId) return prev
        const next = { ...prev, ...account, billingOwner: true }
        if (account.aiAllowed) delete next.accessBlock
        return next
      })
      if (account.aiAllowed) {
        setBillingState(null)
        setUpgradeReason(null)
        setLimitNotice(null)
      }
    }
    window.addEventListener(ACCOUNT_EVENT, onAccount)
    return () => window.removeEventListener(ACCOUNT_EVENT, onAccount)
  }, [])

  useEffect(() => {
    i18n.changeLanguage(resolveUiLanguage(roomLanguage))
  }, [roomLanguage, i18n])

  // Laptops and wide tablets: the mic and live transcript sit in a side pane next to the
  // tabs, so the recorder never has to leave voting or results to see the conversation.
  const wideLayout = useMediaQuery(SPLIT_LAYOUT_QUERY)
  const splitLayout = wideLayout && isRecorder
  const shownView = splitLayout && view === 'record' ? 'statements' : view

  useEffect(() => {
    const root = document.documentElement
    if (shownView === 'record') root.classList.add('room-record-view')
    else root.classList.remove('room-record-view')
    return () => root.classList.remove('room-record-view')
  }, [shownView])

  useEffect(() => {
    if (!connected || tourStartedRef.current || hasOnboarded()) return undefined
    tourStartedRef.current = true
    const timer = setTimeout(() => {
      setTourActive(true)
      tourRef.current = startRoomTour({
        isHost: isHostRef.current,
        isRecorder: isRecorderRef.current,
        setView,
        t,
        onDone: () => {
          setOnboarded()
          setTourActive(false)
          tourRef.current = null
          setView(isRecorderRef.current ? 'record' : 'statements')
        },
      })
    }, 700)
    return () => clearTimeout(timer)
  }, [connected])

  useEffect(() => () => { tourRef.current?.destroy() }, [])

  useEffect(() => {
    if (presence.votingNow <= 0) return undefined
    const t = setTimeout(() => setPresence((p) => ({ ...p, votingNow: 0 })), 8000)
    return () => clearTimeout(t)
  }, [presence])

  useEffect(() => {
    if (view !== 'results' || !connected) return
    requestResults()
    const interval = setInterval(requestResults, 5000)
    return () => clearInterval(interval)
  }, [view, connected])

  useEffect(() => {
    const timers = approveTimersRef.current
    if (!isRecorder) {
      timers.forEach((t) => clearTimeout(t))
      timers.clear()
      return
    }
    const pendingIds = new Set(statements.filter((s) => !s.approved).map((s) => s.id))

    timers.forEach((timer, id) => {
      if (!pendingIds.has(id)) {
        clearTimeout(timer)
        timers.delete(id)
      }
    })

    if (autoApprove) {
      pendingIds.forEach((id) => {
        if (heldIds.has(id) || timers.has(id)) return
        const timer = setTimeout(() => {
          wsRef.current?.send(JSON.stringify({ type: 'approve_statement', statementId: id }))
          timers.delete(id)
        }, AUTO_APPROVE_MS)
        timers.set(id, timer)
      })
    } else {
      timers.forEach((timer) => clearTimeout(timer))
      timers.clear()
    }
  }, [statements, autoApprove, heldIds, isRecorder])

  useEffect(() => {
    const timers = approveTimersRef.current
    return () => {
      timers.forEach((timer) => clearTimeout(timer))
      timers.clear()
      if (cgTimeoutRef.current) clearTimeout(cgTimeoutRef.current)
      if (recommendationsTimeoutRef.current) clearTimeout(recommendationsTimeoutRef.current)
      if (rateNoticeTimeoutRef.current) clearTimeout(rateNoticeTimeoutRef.current)
    }
  }, [])

  const joinPayloadRef = useRef({})
  joinPayloadRef.current = {
    name: displayName,
    language: roomLanguage,
    wantsHost: Boolean(wantsHost),
  }

  const handleWsMessageRef = useRef(() => {})

  handleWsMessageRef.current = (msg) => {
      switch (msg.type) {
        case 'joined': {
          participantIdRef.current = msg.participantId
          const host = Boolean(msg.isHost)
          const recorder = msg.recorderId === msg.participantId
          setIsHost(host)
          isHostRef.current = host
          setIsRecorder(recorder)
          isRecorderRef.current = recorder
          if (!msg.returning) {
            setView(recorder ? 'record' : 'statements')
          }
          setTranscript(msg.transcript || [])
          setStatements(msg.statements || [])
          setTopic(msg.topic || null)
          if (msg.publicId) {
            setPublicId(msg.publicId)
            publicIdRef.current = msg.publicId
          }
          const joinedReportStatus = msg.reportStatus || 'none'
          setReportStatus(joinedReportStatus)
          reportStatusRef.current = joinedReportStatus
          setReportVersion(msg.reportVersion || 0)
          setReportSnapshot(msg.report || null)
          setRoomLanguage(msg.recorderLanguage || 'en')
          setVoteType(msg.voteType || 'binary')
          setVoteTypeLocked(!!msg.voteTypeLocked || !!msg.recording || (msg.transcript?.length > 0))
          if (msg.commonGroundMode) setCgMode(msg.commonGroundMode)
          else if (msg.commonGroundDepth) setCgMode(msg.commonGroundDepth === 'policy' ? 'policy' : 'generic')
          if (typeof msg.commonGroundInstructions === 'string') setCgInstructions(msg.commonGroundInstructions)
          if (typeof msg.voteCommentsPublic === 'boolean') setVoteCommentsPublic(msg.voteCommentsPublic)
          if (typeof msg.expiresAt === 'number') setExpiresAt(msg.expiresAt)
          if (typeof msg.votingOpen === 'boolean') setVotingOpen(msg.votingOpen)
          if (typeof msg.votingLifetimeHours === 'number') setVotingLifetimeHours(msg.votingLifetimeHours)
          setVotingExpiresAt(typeof msg.votingExpiresAt === 'number' ? msg.votingExpiresAt : null)
          if (Array.isArray(msg.votingActivity)) setVotingActivity(msg.votingActivity)
          if (msg.commonGroundHistory) {
            msg.commonGroundHistory.forEach((item) => cgSeenIdsRef.current.add(item.id))
            setCommonGroundHistory(msg.commonGroundHistory)
          }
          setParticipants(msg.participantsStatus || [])
          if (msg.presence) setPresence(msg.presence)
          if (typeof msg.autoApprove === 'boolean') setAutoApprove(msg.autoApprove)
          if (typeof msg.canAddStatement === 'boolean') setCanAddStatement(msg.canAddStatement)
          if (typeof msg.defaultCanAddStatement === 'boolean') setDefaultCanAddStatement(msg.defaultCanAddStatement)
          if (msg.recording) {
            setRecording(true)
            recordingRef.current = true
            if (recorder) {
              ensureMicPipelineRef.current().catch(() => {
                setCaptionError(t('errors.micBlockedHelp'))
              })
            }
          }
          break
        }
        case 'export_access':
          setExportAccess({
            pdf: msg.pdf === true,
            data: msg.data === true,
            summary: msg.summary === true,
            ownerNote: msg.ownerNote === true,
          })
          break
        case 'plan_status': {
          if (msg.billingOwner !== true) {
            setHostPlan(null)
            break
          }
          const next = { ...msg }
          delete next.type
          if (next.aiPaused && !next.aiAllowed) next.accessBlock = 'ai_paused'
          setHostPlan(next)
          if (next.aiAllowed && sessionMinutesLeft(next) > 0) {
            // A plan change or new period: clear grace/paused without touching the room.
            setBillingState((prev) => (prev && prev.status !== 'ok' && prev.status !== 'warn_80' ? null : prev))
            setUpgradeReason((prev) => (prev === 'paused' ? null : prev))
            setLimitNotice(null)
          }
          break
        }
        case 'plan_usage': {
          const fields = { ...msg }
          delete fields.type
          setHostPlan((prev) => (prev?.billingOwner ? { ...prev, ...fields, billingOwner: true } : prev))
          break
        }
        case 'billing_state':
          setBillingState({
            status: msg.status,
            minutesLeft: msg.minutesLeft,
            graceSecondsLeft: msg.graceSecondsLeft,
            reason: msg.reason || null,
          })
          if (msg.status === 'grace') setGraceLeft(Number(msg.graceSecondsLeft || 0))
          if (msg.status === 'paused' && SAFETY_CODES.includes(msg.reason)) {
            // Daily safety limit: resets tomorrow; buying time would not help.
            setHostPlan((prev) => (prev ? { ...prev, accessBlock: msg.reason } : prev))
            setLimitNotice(msg.reason)
          } else if (msg.status === 'paused') {
            setUpgradeReason('paused')
            setHostPlan((prev) => (prev ? { ...prev, accessBlock: 'ai_paused' } : prev))
          }
          break
        case 'plan_limit':
          if (PLAN_BLOCK_CODES.includes(msg.code)) {
            setHostPlan((prev) => (prev ? { ...prev, accessBlock: msg.code } : prev))
            setRecording(false)
            recordingRef.current = false
            if (UPGRADE_CODES.includes(msg.code)) setUpgradeReason('paused')
            else setLimitNotice(msg.code)
          } else if (msg.code === 'feature_locked') {
            setUpgradeReason('feature')
          } else {
            // concurrent_streams, rate_limited: nothing stays blocked.
            setLimitNotice(msg.code)
          }
          break
        case 'rate_limited': {
          // Synthesis asked again too soon: stop the spinner and say how long to wait.
          const seconds = Math.max(1, Math.ceil(Number(msg.retryAfterSeconds) || 30))
          const text = t('errors.synthesisRateLimited', { count: seconds })
          if (msg.kind === 'common_ground') {
            if (cgTimeoutRef.current) clearTimeout(cgTimeoutRef.current)
            setCgPending(false)
            setCgPendingMode(null)
            setCgError(text)
          } else if (msg.kind === 'recommendations') {
            if (recommendationsTimeoutRef.current) clearTimeout(recommendationsTimeoutRef.current)
            setRecommendationsPending(false)
            setRecommendationsError(text)
          } else {
            if (rateNoticeTimeoutRef.current) clearTimeout(rateNoticeTimeoutRef.current)
            setRateNotice(text)
            rateNoticeTimeoutRef.current = setTimeout(() => setRateNotice(''), seconds * 1000)
          }
          break
        }
        case 'ai_status':
          setAiPaused(Boolean(msg.paused))
          break
        case 'room_full':
          setRoomError('room_full')
          break
        case 'error':
          if (msg.code === 'session_not_found') setRoomError('session_not_found')
          break
        case 'participants_status':
          setParticipants(msg.participants || [])
          break
        case 'permissions_updated':
          if (typeof msg.canAddStatement === 'boolean') setCanAddStatement(msg.canAddStatement)
          break
        case 'default_statement_permission_updated':
          if (typeof msg.allowed === 'boolean') setDefaultCanAddStatement(msg.allowed)
          break
        case 'voting_status_updated':
          if (typeof msg.votingOpen === 'boolean') setVotingOpen(msg.votingOpen)
          if (typeof msg.votingLifetimeHours === 'number') setVotingLifetimeHours(msg.votingLifetimeHours)
          setVotingExpiresAt(typeof msg.votingExpiresAt === 'number' ? msg.votingExpiresAt : null)
          if (Array.isArray(msg.votingActivity)) setVotingActivity(msg.votingActivity)
          break
        case 'voting_rejected':
          notify(APP_NAME, t('voting.closedToast'), { tag: 'voting-closed' })
          break
        case 'statement_submitted':
          setStatementSubmitted(true)
          break
        case 'presence':
          setPresence({ here: msg.here || 0, votingNow: msg.votingNow || 0 })
          break
        case 'hosts_updated': {
          const myId = participantIdRef.current
          const host = (msg.hostIds || []).includes(myId)
          const recorder = msg.recorderId === myId
          setIsHost(host)
          isHostRef.current = host
          setIsRecorder(recorder)
          isRecorderRef.current = recorder
          if (!host) {
            setView((prev) => (prev === 'record' || prev === 'participants' || prev === 'settings' ? 'statements' : prev))
          } else if (!recorder) {
            setView((prev) => (prev === 'record' ? 'statements' : prev))
          }
          break
        }
        case 'topic_updated':
          setTopic(msg.topic || null)
          break
        case 'language_updated':
          setRoomLanguage(msg.language || 'en')
          break
        case 'report_status_updated':
          {
            const nextReportStatus = msg.reportStatus || 'none'
            const reportWasPublished = reportStatusRef.current === 'published'
            setReportStatus(nextReportStatus)
            reportStatusRef.current = nextReportStatus
            if (
              !isHostRef.current
              && nextReportStatus === 'published'
              && !reportWasPublished
              && publicIdRef.current
            ) {
              const reportUrl = `/r/${encodeURIComponent(publicIdRef.current)}`
              const copy = getReportCopy(resolveUiLanguage(roomLanguage))
              const notification = notify(APP_NAME, copy.participantReady, {
                tag: `report-published-${msg.reportVersion || 0}`,
              })
              if (notification) {
                notification.onclick = () => {
                  notification.close()
                  window.location.assign(reportUrl)
                }
              }
            }
          }
          setReportVersion(msg.reportVersion || 0)
          if (msg.report) setReportSnapshot(msg.report)
          break
        case 'participant_renamed':
          break
        case 'active_mic':
          break
        case 'session_expired':
          socketRef.current?.close()
          notify(APP_NAME, t('notify.expired'), { tag: 'expired', force: true })
          onLeaveRef.current()
          break
        case 'participant_joined':
        case 'participant_left':
          break
        case 'recording_started':
          setRecording(true)
          setVoteTypeLocked(true)
          recordingRef.current = true
          if (isRecorderRef.current) {
            ensureMicPipelineRef.current().catch(() => {
              setCaptionError(t('errors.micBlockedHelp'))
            })
          }
          notify(APP_NAME, t('notify.recordingStarted'), { tag: 'recording', duration: 4000 })
          break
        case 'recording_stopped':
          setRecording(false)
          recordingRef.current = false
          notify(APP_NAME, t('notify.recordingStopped'), { tag: 'recording', duration: 4000 })
          break
        case 'caption_status':
          setCaptionFinishing(msg.status === 'finalizing')
          break
        case 'caption_delta':
          setPartialCaption((prev) => {
            if (prev?.itemId === msg.itemId) {
              return { ...prev, text: prev.text + msg.delta }
            }
            return {
              itemId: msg.itemId,
              speaker: msg.speaker,
              text: msg.delta,
              timestamp: msg.timestamp,
            }
          })
          break
        case 'caption_error':
          setCaptionError(msg.code ? t(`errors.${msg.code}`) : (msg.message || t('errors.captionsUnavailable')))
          break
        case 'caption_error_resolved':
          setCaptionError((prev) => prev === t(`errors.${msg.code}`) ? '' : prev)
          break
        case 'caption_rejected':
          setPartialCaption((prev) => (
            prev?.itemId === msg.itemId ? null : prev
          ))
          break
        case 'transcript':
          setTranscript((prev) => msg.id && prev.some((entry) => entry.id === msg.id) ? prev : [...prev, msg])
          setPartialCaption((prev) => (
            !prev || !msg.itemId || prev.itemId === msg.itemId ? null : prev
          ))
          break
        case 'transcript_update':
          setTranscript((prev) =>
            prev.map((entry) => entry.id === msg.entry?.id ? msg.entry : entry)
          )
          setPartialCaption((prev) => {
            if (!prev || !msg.entry?.itemIds?.includes(prev.itemId)) return prev
            return null
          })
          break
        case 'statements_updated':
          setStatements(msg.statements)
          if (msg.voteType) setVoteType(msg.voteType)
          break
        case 'vote_type_updated':
          setVoteType(msg.voteType || 'binary')
          break
        case 'vote_updated':
          setStatements((prev) =>
            prev.map((s) =>
              s.id === msg.statementId
                ? {
                    ...s,
                    agrees: msg.agrees,
                    disagrees: msg.disagrees,
                    hasVoted: msg.hasVoted,
                    myVote: msg.myVote,
                    myComment: typeof msg.myComment === 'string' ? msg.myComment : s.myComment,
                    comments: Array.isArray(msg.comments) ? msg.comments : s.comments,
                    lastVoteAt: typeof msg.lastVoteAt === 'number'
                      ? msg.lastVoteAt
                      : (s.lastVoteAt || Date.now() / 1000),
                  }
                : s
            )
          )
          break
        case 'results':
          setResults({ statements: msg.statements, voters: msg.voters, opinionAnalysis: msg.opinionAnalysis, opinionAnalysisError: msg.opinionAnalysisError })
          if (msg.commonGroundHistory) setCommonGroundHistory(msg.commonGroundHistory)
          if (msg.commonGroundMode) setCgMode(msg.commonGroundMode)
          else if (msg.commonGroundDepth) setCgMode(msg.commonGroundDepth === 'policy' ? 'policy' : 'generic')
          break
        case 'common_ground_mode_updated':
          setCgMode(msg.mode || DEFAULT_CG_MODE)
          break
        case 'common_ground_instructions_updated':
          if (typeof msg.instructions === 'string') setCgInstructions(msg.instructions)
          break
        case 'vote_comments_public_updated':
          if (typeof msg.public === 'boolean') setVoteCommentsPublic(msg.public)
          break
        case 'common_ground_pending':
          setCgPending(true)
          setCgPendingMode(msg.mode || msg.depth || DEFAULT_CG_MODE)
          setCgError(null)
          break
        case 'common_ground_history': {
          if (cgTimeoutRef.current) clearTimeout(cgTimeoutRef.current)
          const history = msg.history || []
          if (msg.addedId && !cgSeenIdsRef.current.has(msg.addedId)) {
            cgSeenIdsRef.current.add(msg.addedId)
            const added = history.find((item) => item.id === msg.addedId)
            if (!isHostRef.current && added) {
              setCgPopup(msg.addedId)
            }
          }
          setCommonGroundHistory(history)
          setCgPending(false)
          setCgPendingMode(null)
          break
        }
        case 'common_ground_error':
          if (cgTimeoutRef.current) clearTimeout(cgTimeoutRef.current)
          setCgPending(false)
          setCgPendingMode(null)
          setCgError(msg.code ? t(`errors.${msg.code}`) : (msg.message || t('errors.cgFailed')))
          break
        case 'recommendations_pending':
          setRecommendationsPending(true)
          setRecommendationsError(null)
          break
        case 'recommendations_draft':
          if (recommendationsTimeoutRef.current) clearTimeout(recommendationsTimeoutRef.current)
          setRecommendationsPending(false)
          setRecommendationDrafts({
            unexploredTopics: msg.unexploredTopics || [],
            divisiveIssues: msg.divisiveIssues || [],
            proposedSolutions: msg.proposedSolutions || [],
          })
          break
        case 'recommendations_error':
          if (recommendationsTimeoutRef.current) clearTimeout(recommendationsTimeoutRef.current)
          setRecommendationsPending(false)
          setRecommendationsError(msg.code ? t(`errors.${msg.code}`) : (msg.message || t('errors.recommendationsFailed')))
          break
      }
  }

  useEffect(() => {
    const socket = createRoomSocket({
      sessionId,
      getJoinPayload: () => joinPayloadRef.current,
      onStatus: setConnStatus,
      onSocket: (ws) => { wsRef.current = ws },
      onMessage: (msg) => handleWsMessageRef.current(msg),
    })
    socketRef.current = socket
    return () => {
      socket.close()
      socketRef.current = null
      wsRef.current = null
    }
  }, [sessionId])

  function teardownMic() {
    audioCleanupRef.current?.()
    audioCleanupRef.current = null
    streamRef.current = null
    audioContextRef.current = null
  }

  async function ensureMicPipeline() {
    if (streamRef.current && audioContextRef.current) {
      const track = streamRef.current.getAudioTracks()[0]
      if (track?.readyState === 'live' && !track.muted) {
        if (audioContextRef.current.state === 'suspended') {
          await audioContextRef.current.resume()
        }
        setCaptionError('')
        return
      }
      teardownMic()
    }

    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    })

    const track = stream.getAudioTracks()[0]
    if (!track || track.readyState !== 'live') {
      stream.getTracks().forEach((t) => t.stop())
      throw new Error('Microphone unavailable')
    }

    streamRef.current = stream

    const AudioContextClass = window.AudioContext || window.webkitAudioContext
    const audioContext = new AudioContextClass({ sampleRate: REALTIME_SAMPLE_RATE })
    audioContextRef.current = audioContext
    const source = audioContext.createMediaStreamSource(stream)
    const analyser = audioContext.createAnalyser()
    const processor = audioContext.createScriptProcessor(AUDIO_BUFFER_SIZE, 1, 1)
    const silentOutput = audioContext.createGain()
    analyser.fftSize = 256
    silentOutput.gain.value = 0
    source.connect(analyser)
    source.connect(processor)
    processor.connect(silentOutput)
    silentOutput.connect(audioContext.destination)

    const dataArray = new Uint8Array(analyser.frequencyBinCount)
    const interval = setInterval(() => {
      analyser.getByteFrequencyData(dataArray)
      const level = dataArray.reduce((a, b) => a + b, 0) / dataArray.length / 255
      if (wsRef.current?.readyState === WebSocket.OPEN) {
        wsRef.current.send(JSON.stringify({ type: 'audio_level', level }))
      }
    }, 200)

    processor.onaudioprocess = (event) => {
      if (!isRecorderRef.current) return
      if (!recordingRef.current) return
      if (wsRef.current?.readyState !== WebSocket.OPEN) return

      const input = event.inputBuffer.getChannelData(0)
      const resampled = resampleBuffer(input, audioContext.sampleRate, REALTIME_SAMPLE_RATE)
      const pcm16 = encodePcm16(resampled)
      wsRef.current.send(JSON.stringify({
        type: 'audio_frame',
        audio: arrayBufferToBase64(pcm16),
      }))
    }

    track.onmute = () => setCaptionError(t('errors.micMuted'))
    track.onunmute = () => {
      if (recordingRef.current) setCaptionError('')
    }

    if (audioContext.state === 'suspended') {
      await audioContext.resume()
    }

    audioCleanupRef.current = () => {
      clearInterval(interval)
      track.onmute = null
      track.onunmute = null
      processor.disconnect()
      silentOutput.disconnect()
      stream.getTracks().forEach((t) => t.stop())
      audioContext.close()
    }

    setCaptionError('')
  }

  ensureMicPipelineRef.current = ensureMicPipeline

  useEffect(() => {
    if (!isRecorder) {
      teardownMic()
    }
  }, [isRecorder])

  async function toggleRecording() {
    if (!isRecorder) return
    const nextRecording = !recording
    if (nextRecording && hostPlan?.billingOwner) {
      if (UPGRADE_CODES.includes(hostPlan.accessBlock)) {
        setUpgradeReason('paused')
        return
      }
      // First microphone start in this room with little time left: warn, never block.
      if (!preStartAckRef.current && sessionMinutesLeft(hostPlan) < LOW_TIME_MINUTES) {
        setPreStartOpen(true)
        return
      }
    }
    if (nextRecording) {
      preStartAckRef.current = true
      setLimitNotice(null)
      try {
        await ensureMicPipeline()
      } catch (err) {
        console.error('Failed to start microphone:', err)
        setCaptionError(t('errors.micBlockedHelp'))
        notify(APP_NAME, t('errors.micBlockedHelp'), { tag: 'mic-blocked', force: true })
        return
      }
    }
    wsRef.current?.send(JSON.stringify({ type: 'set_recording', recording: nextRecording }))
  }

  function handleVote(statementId, vote, comment) {
    if (!votingActiveRef.current) {
      notify(APP_NAME, t('voting.closedToast'), { tag: 'voting-closed' })
      return
    }
    const payload = { type: 'vote', statementId, vote }
    if (comment !== undefined) payload.comment = comment
    wsRef.current?.send(JSON.stringify(payload))
  }

  function handleSetVotingOpen(open) {
    setVotingOpen(open)
    wsRef.current?.send(JSON.stringify({ type: 'set_voting_open', open }))
  }

  function requestSetVotingOpen(open) {
    setConfirm({
      title: open ? t('confirm.resumeVotingTitle') : t('confirm.stopVotingTitle'),
      message: open ? t('confirm.resumeVotingMessage') : t('confirm.stopVotingMessage'),
      confirmLabel: open ? t('confirm.resumeVoting') : t('confirm.stopVoting'),
      danger: !open,
      onConfirm: () => handleSetVotingOpen(open),
    })
  }

  function handleSetVotingLifetime(hours) {
    setVotingLifetimeHours(hours)
    wsRef.current?.send(JSON.stringify({ type: 'set_voting_lifetime', hours }))
  }

  function handleToggleAutoApprove(value) {
    setAutoApprove(value)
    wsRef.current?.send(JSON.stringify({ type: 'set_auto_approve', autoApprove: value }))
  }

  function handleSetCgMode(mode) {
    setCgMode(mode)
    wsRef.current?.send(JSON.stringify({ type: 'set_common_ground_mode', mode }))
  }

  function handleSaveCgInstructions(instructions) {
    setCgInstructions(instructions)
    wsRef.current?.send(JSON.stringify({ type: 'set_common_ground_instructions', instructions }))
  }

  function handleToggleVoteCommentsPublic(value) {
    setVoteCommentsPublic(value)
    wsRef.current?.send(JSON.stringify({ type: 'set_vote_comments_public', public: value }))
  }

  function handleToggleStatementPermission(targetId, allowed) {
    wsRef.current?.send(JSON.stringify({ type: 'set_statement_permission', participantId: targetId, allowed }))
  }

  function handleSetDefaultStatementPermission(allowed) {
    setDefaultCanAddStatement(allowed)
    wsRef.current?.send(JSON.stringify({ type: 'set_default_statement_permission', allowed }))
  }

  function handleToggleHost(targetId, makeHost) {
    wsRef.current?.send(JSON.stringify({ type: 'set_host', participantId: targetId, host: makeHost }))
  }

  function requestToggleHost(p) {
    setConfirm({
      title: p.isHost ? t('confirm.revokeHostTitle') : t('confirm.makeHostTitle', { name: p.name }),
      message: p.isHost
        ? t('confirm.revokeHostMessage', { name: p.name })
        : t('confirm.makeHostMessage', { name: p.name }),
      confirmLabel: p.isHost ? t('confirm.revokeHost') : t('confirm.makeHost'),
      danger: p.isHost,
      onConfirm: () => handleToggleHost(p.id, !p.isHost),
    })
  }

  function handleSetRecorder(targetId) {
    wsRef.current?.send(JSON.stringify({ type: 'set_recorder', participantId: targetId }))
  }

  function requestSetRecorder(p) {
    const isYou = p.id === participantIdRef.current
    setConfirm({
      title: isYou ? t('confirm.takeMicTitle') : t('confirm.giveMicTitle', { name: p.name }),
      message: isYou
        ? t('confirm.takeMicMessage')
        : t('confirm.giveMicMessage', { name: p.name }),
      confirmLabel: isYou ? t('confirm.takeMic') : t('confirm.giveMic'),
      danger: false,
      onConfirm: () => handleSetRecorder(p.id),
    })
  }

  function requestLeave() {
    setConfirm({
      title: t('confirm.leaveTitle'),
      message: t('confirm.leaveMessage'),
      confirmLabel: t('confirm.leave'),
      danger: true,
      onConfirm: onLeave,
    })
  }

  function startEditName() {
    setNameDraft(displayName)
    setEditingName(true)
  }

  function saveDisplayName() {
    const trimmed = nameDraft.trim()
    if (!trimmed || trimmed.length < 2) return
    if (trimmed !== displayName) {
      wsRef.current?.send(JSON.stringify({ type: 'rename', name: trimmed }))
      setDisplayName(trimmed)
      saveName(trimmed)
      saveSession({ sessionId, userName: trimmed, userLanguage, wantsHost })
    }
    setEditingName(false)
  }

  function handleNameKeyDown(e) {
    if (e.key === 'Enter') {
      e.preventDefault()
      saveDisplayName()
    } else if (e.key === 'Escape') {
      setEditingName(false)
    }
  }

  function startEditTopic() {
    setTopicDraft(topic || '')
    setEditingTopic(true)
  }

  function handleLanguageChange(code) {
    setRoomLanguage(code)
    wsRef.current?.send(JSON.stringify({ type: 'set_language', language: code }))
    if (isRecorder) {
      saveSession({ sessionId, userName: displayName, userLanguage: code, wantsHost })
    }
  }

  function saveTopic() {
    const trimmed = topicDraft.trim()
    if (trimmed !== (topic || '')) {
      wsRef.current?.send(JSON.stringify({ type: 'set_topic', topic: trimmed }))
      setTopic(trimmed || null)
    }
    setEditingTopic(false)
  }

  function handleTopicKeyDown(e) {
    if (e.key === 'Enter') {
      e.preventDefault()
      saveTopic()
    } else if (e.key === 'Escape') {
      setEditingTopic(false)
    }
  }

  function requestResults() {
    wsRef.current?.send(JSON.stringify({ type: 'get_results' }))
  }

  function requestCommonGround(analysis, mode = cgMode) {
    // Policy evidence is built on the server; generic still uses the Results cluster summary.
    if (mode !== 'policy' && !analysis) return
    if (cgTimeoutRef.current) clearTimeout(cgTimeoutRef.current)
    setCgPending(true)
    setCgPendingMode(mode)
    setCgError(null)
    const msg =
      mode === 'policy'
        ? { type: 'get_common_ground', mode }
        : { type: 'get_common_ground', analysis, mode }
    wsRef.current?.send(JSON.stringify(msg))
    cgTimeoutRef.current = setTimeout(() => {
      setCgPending(false)
      setCgPendingMode(null)
      setCgError(t('errors.cgTimeout'))
    }, 80000)
  }

  function endorseCommonGround(cgId) {
    if (!cgId) return
    wsRef.current?.send(JSON.stringify({ type: 'endorse_common_ground', id: cgId }))
  }

  function finalizeReport() {
    wsRef.current?.send(JSON.stringify({
      type: reportStatus === 'stale' ? 'regenerate_report' : 'finalize_report',
    }))
  }

  function publishReport() {
    wsRef.current?.send(JSON.stringify({ type: 'publish_report' }))
  }

  function dismissCommonGround(cgId) {
    if (!cgId) return
    setCgError(null)
    wsRef.current?.send(JSON.stringify({ type: 'dismiss_common_ground', id: cgId }))
  }

  function voteCommonGround(cgId, vote, reason = '') {
    if (!cgId) return
    wsRef.current?.send(JSON.stringify({ type: 'vote_common_ground', id: cgId, vote, reason }))
  }

  function handleApprove(statementId) {
    wsRef.current?.send(JSON.stringify({ type: 'approve_statement', statementId }))
  }

  function handleReject(statementId) {
    const timer = approveTimersRef.current.get(statementId)
    if (timer) {
      clearTimeout(timer)
      approveTimersRef.current.delete(statementId)
    }
    wsRef.current?.send(JSON.stringify({ type: 'reject_statement', statementId }))
  }

  function handleAddStatement(text) {
    setStatementSubmitted(false)
    wsRef.current?.send(JSON.stringify({ type: 'add_statement', text }))
  }

  function handleEditStatement(statementId, text) {
    wsRef.current?.send(JSON.stringify({ type: 'edit_statement', statementId, text }))
  }

  function handleDeleteStatement(statement) {
    const voteTotal = (statement.agrees || 0) + (statement.disagrees || 0)
    setConfirm({
      title: t('statements.deleteConfirmTitle'),
      message: voteTotal > 0
        ? t('statements.deleteConfirmWithVotes', { count: voteTotal })
        : t('statements.deleteConfirmMessage'),
      confirmLabel: t('statements.deleteStatement'),
      danger: true,
      onConfirm: () => {
        wsRef.current?.send(JSON.stringify({ type: 'delete_statement', statementId: statement.id }))
        if (view === 'results') requestResults()
      },
    })
  }

  function requestRecommendations(count, analysis) {
    if (!analysis) return
    if (recommendationsTimeoutRef.current) clearTimeout(recommendationsTimeoutRef.current)
    setRecommendationsPending(true)
    setRecommendationsError(null)
    wsRef.current?.send(JSON.stringify({ type: 'generate_recommendations', count, analysis }))
    recommendationsTimeoutRef.current = setTimeout(() => {
      setRecommendationsPending(false)
      setRecommendationsError(t('errors.recommendationsTimeout'))
    }, 60000)
  }

  function publishRecommendations(texts) {
    wsRef.current?.send(JSON.stringify({ type: 'publish_tensions', texts }))
    setRecommendationDrafts(null)
    setRecommendationsError(null)
  }

  function clearRecommendationDrafts() {
    setRecommendationDrafts(null)
    setRecommendationsError(null)
  }

  function handleHold(statementId) {
    const timer = approveTimersRef.current.get(statementId)
    if (timer) {
      clearTimeout(timer)
      approveTimersRef.current.delete(statementId)
    }
    setHeldIds((prev) => new Set(prev).add(statementId))
  }

  const activeLanguage = getLanguage(roomLanguage) || getLanguage('en')
  const cgPopupItem = cgPopup ? commonGroundHistory.find((item) => item.id === cgPopup) : null
  const reportCopy = getReportCopy(resolveUiLanguage(roomLanguage))
  const publicReportUrl = publicId ? `/r/${encodeURIComponent(publicId)}` : null
  const participantCanOpenReport = (
    !isHost
    && publicReportUrl
    && ['published', 'stale'].includes(reportStatus)
  )
  // v2: synthesis (common ground, recommendations, report) is on every plan, rate limited
  // server-side. Only custom common-ground instructions depend on the plan.
  const isBillingOwner = hostPlan?.billingOwner === true
  const planFeatures = isBillingOwner ? hostPlan.features || null : null
  const planBlocked = isBillingOwner && Boolean(hostPlan?.accessBlock)
  const commonGroundLocked = false
  const recommendationsLocked = false
  const reportRegenerateLocked = false
  const publicResultsLocked = false
  const cgInstructionsLocked = Boolean(planFeatures && planFeatures.customCgInstructions === false)
  const maxHosts = isBillingOwner && typeof hostPlan.maxCohosts === 'number' ? hostPlan.maxCohosts + 1 : undefined
  const billingStatus = billingState?.status || 'ok'
  const meterMinutes = isBillingOwner ? sessionMinutesLeft(hostPlan) : 0
  const fraction = isBillingOwner ? usedFraction(hostPlan) : null
  let bannerKind = null
  if (isBillingOwner) {
    if (billingStatus === 'grace' && recording && graceLeft > 0) bannerKind = 'grace'
    else if (
      UPGRADE_CODES.includes(hostPlan.accessBlock)
      || (billingStatus === 'paused' && !SAFETY_CODES.includes(billingState?.reason))
    ) bannerKind = upgradeReason ? null : 'paused'
    else if (
      !warn80Dismissed
      && meterMinutes > 0
      && (billingStatus === 'warn_80' || (fraction != null && fraction >= WARN_FRACTION))
    ) bannerKind = 'warn80'
  }

  function dismissWarn80() {
    writeFlag(warn80Key(hostPlan))
    setWarn80Dismissed(true)
  }

  function openCommonGroundResults() {
    setView('results')
    setCgPopup(null)
  }

  function updateTabsScrollHint() {
    const el = tabsScrollRef.current
    const wrap = tabsWrapRef.current
    if (!el || !wrap) return
    const atEnd = el.scrollLeft + el.clientWidth >= el.scrollWidth - 4
    const overflowing = el.scrollWidth > el.clientWidth + 4
    wrap.classList.toggle('scroll-end', atEnd || !overflowing)
  }

  useEffect(() => {
    updateTabsScrollHint()
    window.addEventListener('resize', updateTabsScrollHint)
    return () => window.removeEventListener('resize', updateTabsScrollHint)
  }, [isHost, isRecorder, splitLayout])

  // Keep the active tab visible when the tab strip scrolls (narrow screens, long labels).
  useEffect(() => {
    const el = tabsScrollRef.current
    const active = el?.querySelector('.tab.active')
    if (!el || !active || el.scrollWidth <= el.clientWidth) return
    const target = active.offsetLeft - (el.clientWidth - active.offsetWidth) / 2
    el.scrollTo({ left: Math.max(0, target), behavior: 'smooth' })
  }, [view])

  if (roomError) {
    return (
      <div className="room room-blocked" data-testid="room-blocked">
        <p>{t(roomError === 'room_full' ? 'plans.roomFull' : 'plans.sessionMissing')}</p>
        <button type="button" className="btn primary" onClick={onLeave}>{t('room.leave')}</button>
      </div>
    )
  }

  const recordView = (
    <div className="record-view" data-testid="record-view">
      <button
        className={`record-btn ${recording ? 'active' : ''}`}
        onClick={toggleRecording}
        disabled={!connected || !isRecorder || (planBlocked && !recording && !UPGRADE_CODES.includes(hostPlan?.accessBlock))}
      >
        <span className="record-dot" />
        {isRecorder ? (recording ? t('room.stop') : t('room.record')) : t('room.listening')}
      </button>

      <Suspense fallback={<p role="status">{t('transcript.preparing')}</p>}>
        <Transcript entries={tourActive ? TOUR_TRANSCRIPT : transcript} partial={tourActive ? null : partialCaption} error={tourActive ? '' : captionError} finishing={!tourActive && captionFinishing} recording={recording} language={roomLanguage} sessionId={sessionId} allowExport={!tourActive && exportAccess.data} />
      </Suspense>
    </div>
  )

  return (
    <div className={`room${shownView === 'record' ? ' room-record' : ''}${splitLayout ? ' room-split' : ''}`}>
      <div className="room-top">
        <div className="room-bar">
          <div className="room-status">
            <span
              className={`status-dot ${connStatus === 'live' ? 'online' : connStatus === 'reconnecting' ? 'reconnecting' : 'offline'}`}
              aria-hidden="true"
            />
            <span className="status-text" data-testid="conn-status">
              {connStatus === 'live' && t('room.status.live')}
              {connStatus === 'connecting' && t('room.status.connecting')}
              {connStatus === 'reconnecting' && t('room.status.reconnecting')}
              {connStatus === 'offline' && t('room.status.disconnected')}
            </span>
            {isHost && <span className="host-badge" data-testid="host-badge">{t('room.hostBadge')}</span>}
            {isHost && isBillingOwner && (
              <UsageMeter plan={hostPlan} onOpen={() => setUpgradeReason('more')} />
            )}
            {isHost && !isBillingOwner && aiPaused && (
              <span className="ai-paused-chip" data-testid="ai-paused-chip">{t('billing.aiPaused')}</span>
            )}
          </div>
          <div className="room-actions">
            <span className="room-lang-pill" data-testid="room-language" title={activeLanguage.label}>
              <span className="room-lang-flag" aria-hidden="true">{activeLanguage.flag}</span>
              <span className="room-lang-text">{activeLanguage.label}</span>
            </span>
            <ThemeToggle />
            <button className="icon-btn" onClick={() => setShowShare(true)} data-testid="share-btn">
              {t('room.share')}
            </button>
            <button className="link-btn" onClick={requestLeave} data-testid="leave-btn">{t('room.leave')}</button>
          </div>
        </div>

        <div className="room-subbar">
          <button
            className="code-pill"
            onClick={() => setShowShare(true)}
            title={t('room.shareSession')}
            data-testid="code-pill"
          >
            <span className="code-pill-label">{t('room.code')}</span>
            <span className="code-pill-value">{sessionId}</span>
          </button>
          {presence.here > 0 && (
            <span className="presence-pill" data-testid="presence-pill">
              <span className="presence-here">
                <span className="presence-here-dot" aria-hidden="true" />
                {t('room.here', { count: presence.here })}
              </span>
              {presence.votingNow > 0 && (
                <span className="presence-voting" data-testid="presence-voting">
                  <span className="presence-voting-dot" aria-hidden="true" />
                  {t('room.voting', { count: presence.votingNow })}
                </span>
              )}
            </span>
          )}
        </div>

        <div className="room-fields">
          <div className="field-block" data-testid="topic-field">
            <span className="field-tag">{t('room.topic')}</span>
            {editingTopic ? (
              <div className="field-edit">
                <input
                  type="text"
                  className="field-edit-input"
                  value={topicDraft}
                  onChange={(e) => setTopicDraft(e.target.value)}
                  onKeyDown={handleTopicKeyDown}
                  autoFocus
                  maxLength={200}
                  placeholder={t('room.topicPlaceholder')}
                  aria-label={t('room.editTopic')}
                  data-testid="topic-edit-input"
                />
                <button className="icon-btn sm" onClick={saveTopic} data-testid="topic-save-btn">{t('common.save')}</button>
              </div>
            ) : isHost ? (
              <button
                className="field-value editable"
                onClick={startEditTopic}
                title={t('room.editTopic')}
                data-testid="topic-edit-btn"
              >
                <span className={`field-value-text ${topic ? '' : 'placeholder'}`}>
                  {topic || t('room.addTopic')}
                </span>
                <EditIcon />
              </button>
            ) : (
              <span className="field-value" data-testid="room-topic">
                <span className={`field-value-text ${topic ? '' : 'placeholder'}`}>
                  {topic || t('room.noTopic')}
                </span>
              </span>
            )}
          </div>

          <div className="field-block" data-testid="room-user">
            <span className="field-tag">{t('room.yourName')}</span>
            {editingName ? (
              <div className="field-edit">
                <input
                  type="text"
                  className="field-edit-input"
                  value={nameDraft}
                  onChange={(e) => setNameDraft(e.target.value)}
                  onKeyDown={handleNameKeyDown}
                  autoFocus
                  maxLength={120}
                  aria-label={t('room.editName')}
                  data-testid="name-edit-input"
                />
                <button className="icon-btn sm" onClick={saveDisplayName} data-testid="name-save-btn">{t('common.save')}</button>
              </div>
            ) : (
              <button
                className="field-value editable"
                onClick={startEditName}
                title={t('room.editName')}
                data-testid="name-edit-btn"
              >
                <span className="field-value-text">{displayName}</span>
                <EditIcon />
              </button>
            )}
          </div>
        </div>
      </div>

      {isHost && isBillingOwner && (bannerKind || limitNotice) && (
        <div className="room-billing" data-testid="room-billing">
          <HostBillingBanner
            kind={bannerKind}
            minutesLeft={meterMinutes}
            graceSecondsLeft={graceLeft}
            onUpgrade={() => setUpgradeReason(bannerKind === 'grace' || bannerKind === 'paused' ? 'paused' : 'more')}
            onDismiss={dismissWarn80}
          />
          {limitNotice && !bannerKind && (
            <p className="plan-limit-note" role="status" data-testid="plan-limit-note">
              {t(`billing.limits.${limitNotice}`, { defaultValue: t('billing.limits.generic') })}
            </p>
          )}
        </div>
      )}

      {isHost && rateNotice && (
        <p className="plan-limit-note" role="status" data-testid="rate-limit-note">{rateNotice}</p>
      )}

      {upgradeReason && isBillingOwner && (
        <UpgradeDialog
          reason={upgradeReason}
          currentPlanId={hostPlan.planId}
          inRoom
          returnTo="/"
          onClose={() => setUpgradeReason(null)}
        />
      )}

      {preStartOpen && isBillingOwner && (
        <PreStartWarning
          modal
          minutesLeft={meterMinutes}
          aiAvailable={meterMinutes > 0}
          onClose={() => setPreStartOpen(false)}
          onContinue={() => {
            preStartAckRef.current = true
            setPreStartOpen(false)
            toggleRecording()
          }}
          onUpgrade={() => {
            setPreStartOpen(false)
            setUpgradeReason('low')
          }}
        />
      )}

      {showShare && (
        <ShareModal sessionId={sessionId} topic={topic} publicId={publicId} onClose={() => setShowShare(false)} />
      )}

      {cgPopupItem && !isHost && (
        <CommonGroundPopup
          item={cgPopupItem}
          onView={openCommonGroundResults}
          onClose={() => setCgPopup(null)}
          onVote={voteCommonGround}
        />
      )}

      {participantCanOpenReport && (
        <section
          className="participant-report-banner"
          role="status"
          aria-live="polite"
          data-testid="participant-report-banner"
        >
          <span className="participant-report-icon" aria-hidden="true">✓</span>
          <div className="participant-report-copy">
            <strong>{reportCopy.published}</strong>
            <span>{reportCopy.participantReady}</span>
          </div>
          <a
            className="participant-report-link"
            href={publicReportUrl}
            target="_blank"
            rel="noreferrer"
            data-testid="participant-report-link"
          >
            {reportCopy.openReport}
          </a>
        </section>
      )}

      <div className="room-body">
        {splitLayout && <aside className="room-aside" aria-label={t('tabs.record')}>{recordView}</aside>}
        <div className="room-main">
          <div className="tabs-wrap" ref={tabsWrapRef} data-testid="tabs-wrap">
          <div className="tabs" ref={tabsScrollRef} onScroll={updateTabsScrollHint}>
            {isRecorder && !splitLayout && (
              <button
                className={`tab ${shownView === 'record' ? 'active' : ''}`}
                onClick={() => setView('record')}
                data-testid="tab-record"
              >
                {t('tabs.record')}
              </button>
            )}
            <button
              className={`tab ${shownView === 'statements' ? 'active' : ''}`}
              onClick={() => setView('statements')}
              data-testid="tab-vote"
            >
              {t('tabs.vote')}
              {isHost && pendingCount > 0 && (
                <span className="badge pending" data-testid="pending-badge">{pendingCount}</span>
              )}
              {unvotedCount > 0 && <span className="badge">{unvotedCount}</span>}
            </button>
            <button
              className={`tab ${shownView === 'results' ? 'active' : ''}`}
              onClick={() => setView('results')}
            >
              {t('tabs.results')}
            </button>
            {isHost && (
              <button
                className={`tab ${shownView === 'participants' ? 'active' : ''}`}
                onClick={() => setView('participants')}
                data-testid="tab-participants"
              >
                {t('tabs.participants')}
                {participants.length > 0 && <span className="badge">{participants.length}</span>}
              </button>
            )}
            {isHost && (
              <button
                className={`tab ${shownView === 'settings' ? 'active' : ''}`}
                onClick={() => setView('settings')}
                data-testid="tab-settings"
              >
                {t('tabs.settings')}
              </button>
            )}
          </div>
            <span className="tabs-scroll-hint" aria-hidden="true">
              <svg viewBox="0 0 24 24" width="16" height="16">
                <path fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" d="M9 6l6 6-6 6" />
              </svg>
            </span>
          </div>

          {!splitLayout && shownView === 'record' && recordView}
          {shownView === 'statements' && (
            <StatementsPanel
              statements={tourActive ? TOUR_STATEMENTS : statements}
              onVote={tourActive ? noop : handleVote}
              isHost={isHost}
              isRecorder={isRecorder}
              onApprove={tourActive ? noop : handleApprove}
              onReject={tourActive ? noop : handleReject}
              onEditStatement={tourActive ? noop : handleEditStatement}
              onDeleteStatement={tourActive ? noop : handleDeleteStatement}
              onAddStatement={tourActive ? noop : handleAddStatement}
              canAddStatement={canAddStatement}
              statementSubmitted={statementSubmitted}
              onClearStatementSubmitted={() => setStatementSubmitted(false)}
              autoApprove={autoApprove}
              heldIds={heldIds}
              onHold={tourActive ? noop : handleHold}
              voteType={voteType}
              votingActive={tourActive ? true : votingActive}
            />
          )}
          {shownView === 'results' && (
            <ResultsPanel
              statements={tourActive ? TOUR_STATEMENTS : statements}
              results={tourActive ? TOUR_RESULTS : results}
              isHost={isHost}
              topic={tourActive ? 'Essentials for a fair society' : topic}
              sessionId={sessionId}
              voteType={voteType}
              commonGroundHistory={tourActive ? TOUR_COMMON_GROUND_HISTORY : commonGroundHistory}
              cgPending={tourActive ? false : cgPending}
              cgPendingMode={tourActive ? null : cgPendingMode}
              cgError={tourActive ? null : cgError}
              defaultMode={cgMode}
              onGenerateCommonGround={tourActive ? noop : requestCommonGround}
              onDismissCommonGround={tourActive ? noop : dismissCommonGround}
              onVoteCommonGround={tourActive ? noop : voteCommonGround}
              onEndorseCommonGround={tourActive ? noop : endorseCommonGround}
              recommendationsPending={tourActive ? false : recommendationsPending}
              recommendationsError={tourActive ? null : recommendationsError}
              recommendationDrafts={tourActive ? null : recommendationDrafts}
              onGenerateRecommendations={tourActive ? noop : requestRecommendations}
              onPublishRecommendations={tourActive ? noop : publishRecommendations}
              onClearRecommendationDrafts={tourActive ? noop : clearRecommendationDrafts}
              publicId={publicId}
              reportStatus={tourActive ? 'none' : reportStatus}
              reportSnapshot={tourActive ? null : reportSnapshot}
              reportVersion={tourActive ? 0 : reportVersion}
              onRefreshThemes={tourActive ? noop : () => wsRef.current?.send(JSON.stringify({type:'get_results', refreshThemes:true}))}
              onFinalizeReport={tourActive ? noop : finalizeReport}
              onPublishReport={tourActive ? noop : publishReport}
              commonGroundLocked={tourActive ? false : commonGroundLocked}
              recommendationsLocked={tourActive ? false : recommendationsLocked}
              reportRegenerateLocked={tourActive ? false : reportRegenerateLocked}
              publicResultsLocked={tourActive ? false : publicResultsLocked}
              exportAccess={exportAccess}
            />
          )}
          {shownView === 'participants' && isHost && (
            <ParticipantsPanel
              participants={tourActive ? TOUR_PARTICIPANTS : participants}
              currentId={tourActive ? 'you' : participantIdRef.current}
              canManageHosts={isHost}
              maxHosts={maxHosts}
              onToggleHost={requestToggleHost}
              onSetRecorder={requestSetRecorder}
              onToggleStatementPermission={handleToggleStatementPermission}
            />
          )}
          {shownView === 'settings' && isHost && (
            <SettingsPanel
              roomLanguage={roomLanguage}
              onLanguageChange={handleLanguageChange}
              cgMode={cgMode}
              onCgModeChange={handleSetCgMode}
              cgInstructions={cgInstructions}
              onSaveCgInstructions={handleSaveCgInstructions}
              voteCommentsPublic={voteCommentsPublic}
              onToggleVoteCommentsPublic={handleToggleVoteCommentsPublic}
              autoApprove={autoApprove}
              onToggleAutoApprove={handleToggleAutoApprove}
              voteType={voteType}
              voteTypeLocked={voteTypeLocked}
              defaultCanAddStatement={defaultCanAddStatement}
              onToggleDefaultStatementPermission={handleSetDefaultStatementPermission}
              votingOpen={votingOpen}
              votingLifetimeHours={votingLifetimeHours}
              votingExpiresAt={votingExpiresAt}
              votingActivity={votingActivity}
              onSetVotingOpen={requestSetVotingOpen}
              onSetVotingLifetime={handleSetVotingLifetime}
              commonGroundLocked={commonGroundLocked}
              cgInstructionsLocked={cgInstructionsLocked}
            />
          )}

        </div>
      </div>

      {confirm && (
        <ConfirmDialog
          title={confirm.title}
          message={confirm.message}
          confirmLabel={confirm.confirmLabel}
          danger={confirm.danger}
          onConfirm={() => {
            confirm.onConfirm?.()
            setConfirm(null)
          }}
          onCancel={() => setConfirm(null)}
        />
      )}
    </div>
  )
}
