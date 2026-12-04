export interface UploadJob {
  id: string;
  listingId: string;
  fileName: string;
  s3Key?: string;
  documentUrl?: string;
  status: 'pending' | 'processing' | 'completed' | 'failed';
  retryCount: number;
  nextRetryAt?: Date;
  isRetryable?: boolean;
  error?: string;
}

export const MAX_RETRIES = 6;

/** The cron claims a job that is pending, or failed with retries left and its retry time reached. */
export function claimFilter(now: Date) {
  return {
    $or: [
      { status: 'pending' },
      { status: 'failed', isRetryable: { $ne: false }, retryCount: { $lt: MAX_RETRIES }, nextRetryAt: { $lte: now } },
    ],
  };
}

export declare const jobRepository: {
  markCompleted(id: string, documentId: string): Promise<void>;
  markFailed(id: string, err: unknown): Promise<void>;
};
