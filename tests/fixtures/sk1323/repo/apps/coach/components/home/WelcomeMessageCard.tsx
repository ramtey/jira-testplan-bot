import React from "react";
import { Pressable, View } from "react-native";
import { router } from "expo-router";
import { H4, P } from "@/components/ui/typography";
import { useGetUserInfo } from "@/hooks/db";

export function WelcomeMessageCard() {
	const { data: userInfo } = useGetUserInfo();
	const showEmptyProfile = !userInfo?.first_name && !userInfo?.last_name;

	if (showEmptyProfile) {
		return (
			<Pressable
				onPress={() =>
					router.push("/(app)/(protected)/(onboarding)/user-info-personal")
				}
			>
				<View>
					<H4>Finish your profile</H4>
					<P>Let's start out with some details about yourself!</P>
				</View>
			</Pressable>
		);
	}
	return <View><H4>Welcome back, {userInfo?.first_name}</H4></View>;
}
