import { useEffect } from "react";
import { router } from "expo-router";
import { useGetUserInfo } from "../db";
import { useBoolVariation } from "@launchdarkly/react-native-client-sdk";
import { LD_KEYS } from "@/config/launchdarkly";

/**
 * Sends a user who has not finished onboarding to the first onboarding step.
 */
export const useStartOnboarding = () => {
	const { data: userInfo, isLoading } = useGetUserInfo();
	const isNameRequired = useBoolVariation(LD_KEYS.requireOnboardingName, false);

	useEffect(() => {
		if (!isLoading && (!userInfo || !userInfo.onboarding_completed_at)) {
			if (isNameRequired && (!userInfo?.first_name || !userInfo?.last_name)) {
				router.push("/(app)/(protected)/(onboarding)/user-info-personal");
			} else {
				router.push("/(app)/(protected)/(onboarding)/deals-closed?backButton=false");
			}
		}
	}, [isLoading, userInfo, isNameRequired]);
};
